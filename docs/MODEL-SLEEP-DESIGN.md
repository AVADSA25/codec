# Model sleep: the local model leaves memory when nobody uses it

Status: approved by the owner (12 Dec 2026, "Yes go, build all 3 parts"); built in this PR.

## What

The model server (PM2 `qwen3.6`, `scripts/start_model_server.sh` -> `scripts/mlx_pinned_server.py`)
drops the model from memory after a set time with no request (15 minutes on the Studio). The
process keeps running and keeps answering `/health` and `/v1/models`. The next request loads the
model again and is then answered as usual. Nothing else in CODEC has to know.

## Why

The owner, 12 Dec 2026: "I really want to keep the RAM on the Mac Studio like highway ... when we
don't need it, I'm okay to wait 2 minutes for it to load ... just like a diesel engine."

Measured on the Studio the same day (`footprint` over every PM2 app and its children):

| What | Memory |
|---|---|
| All online PM2 apps | 33.9 GB |
| `qwen3.6` (Qwen4-35B-A3B 4-bit) | 31.0 GB, 30 GB of it in the compressor |
| Kokoro TTS server | 0.9 GB |
| Every other CODEC app together | under 1.5 GB |

From 15:02 to 19:11 no request reached the model, and it held 31 GB for those 4 hours. The other
CODEC apps already load their big models only while used (image jobs, UI-TARS, voice 02 clone,
whisper-stt). The model server is the one that does not.

## Proof on a spare server

A spare pinned server (same venv, mlx-vlm 0.8.4, `mlx-community/Qwen3-4B-4bit`, port 8199,
stopped after the test):

- `POST /unload` took 0.1 s; footprint went from 2,376 MB to 172 MB.
- `/health` then reported no loaded model; `/v1/models` still answered 200.
- The next chat request loaded the model by itself (the pin passes the pinned id through to
  mlx-vlm's `get_cached_model`) and answered in 1.3 s; the one after in 0.18 s.

mlx-vlm has no idle timer of its own. Only the timer is new.

## How

### Part 1: idle timer in the pinned server (the change)

`scripts/mlx_pinned_server.py` gets an idle watcher, installed next to the pin:

- An ASGI middleware counts requests in flight and stamps when the last one ended. Only `POST`
  requests other than `/unload` count. `GET /health` and `GET /v1/models` neither wake the model
  nor reset the timer: the heartbeat and `codec_alerts` probe every minute and would keep it awake.
- A daemon thread checks every 30 s. It unloads when all hold: a model is loaded, nothing is in
  flight, no load is in progress, and the last request ended more than `idle_minutes` ago. It
  calls mlx-vlm's own `unload_model_sync` (the function `POST /unload` uses) and prints one line:
  `mlx_pinned_server: model unloaded after N min idle`.
- A request that arrives while it unloads waits on mlx-vlm's own load path, as in the test.
- Setting: env `MODEL_IDLE_UNLOAD_MIN`, read at start. Unset or 0 = off, the server behaves byte
  for byte as today. The Studio's PM2 env sets 15 (same way as `APC_ENABLED`, saved with
  `pm2 save`). The buyer app (launchd) stays off until a separate decision.
- If mlx-vlm's internals are not what the watcher expects (a newer version), the watcher stays
  off and says so on stderr, like the pin probe. It never stops the server from starting.

### Part 2: image jobs unload the model first

Before every Create-image job, `codec_image` asks the model server to unload (`POST /codec/sleep`,
this Mac only, through `codec_models.sleep_local_model`). The server waits up to 30 s for requests
in flight, unloads (0.1 s) and keeps running. The job writes the pause marker first with
`kind: "slept"`, so a local chat or voice request during the job gets the pause line instead of
loading 30 GB next to the image. At the end the job deletes the marker; nothing is started.
A dashboard that died mid-job leaves a marker with a dead owner: the start-up recovery deletes a
`slept` marker without a restart.

It is skipped while a voice call, Vibe run or Project agent works (`codec_model_guard.work_holds`),
with `image.sleep_local_model: false` and with `IMAGE_PAUSE_ENABLED=false`. When the server does
not unload (`unsupported` on a server without the sleep, `busy`, `unreachable`, `error`), the old
memory check and the old pause (stop and start the PM2 app) run as before. It fixes the miss seen
on 12 Dec: the old check counted inactive pages as free, did not pause the model, and swap went
from 11 to 23 GB during one picture. One `model_server_slept` audit line per job.

### Part 3: warm start

The chat page calls `POST /api/chat/warm` when it opens, when it comes back into view and when the
message box gets focus (at most once a minute). `codec_models.warm_local_model` sends the 1-token
probe the model switch uses, in a daemon thread, one at a time, only when chat is on the local
model, `/health` reports no loaded model, and no image job or pause runs. Nothing goes to a cloud
model. A voice call already loads the model at its start (`codec_voice._warm_voice_llm`); that is
unchanged.

## What the owner will notice

- The first message after 15 quiet minutes waits for the model to load. Qwen4 measured about
  12 s from a warm disk cache on 12 Dec; the live check measures it cold. He accepts up to 2 min.
- The prompt cache (APC) is emptied when the model sleeps; it fills again on the next requests.
- The first wake-word command after a quiet spell is slower in the same way.

## What does not change

- `codec_alerts` probes `/v1/models`: still 200, so no false alarm and no restart.
- The model guard reads the footprint: lower while asleep, no action.
- `codec_models.local_server_online()` reads PM2 status: still online.
- Model switches still restart the process. In-place switching stays off: the server only ever
  reloads the one model it was started with.
- No new process, no new PM2 app, no LaunchAgent.

## Tests

- `tests/test_model_pin.py` style tests for the watcher with a fake runtime: unloads after the
  time; not while a request is in flight; not while loading; GETs do not reset the timer; off when
  unset or 0; off with a message when internals are missing.
- Live check on the Studio: set 2 minutes, wait, read the footprint drop, send one chat request,
  time the reload, check APC is back on (`/health` `apc_enabled`), then set 15.

## Rollback

Set `MODEL_IDLE_UNLOAD_MIN=0` in the PM2 env and restart `qwen3.6`, or revert the PR.

## Not in this change

- Kokoro (0.9 GB) could drop its model after idle the same way (mlx-audio `DELETE /v1/models`).
  It is the speech fallback and small; left for later.
- Apps outside CODEC (`ava-litellm` 0.55 GB, `insta-growth` 0.2 GB) and the Mac's own apps
  (Chrome, Claude sessions, Teams, Outlook) are the owner's call.
