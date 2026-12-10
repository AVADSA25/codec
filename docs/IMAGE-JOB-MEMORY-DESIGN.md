# Create image next to a 31 GB local model (design, 11 Dec 2026)

Owner's word: "Design image job yes smaller". Approved 11 Dec 2026 ("Yes go"). Built (parts 1 and 2,
tests with fakes only); not yet verified live: the live check below is still to run, and
`min_free_gb` defaults to the estimate 22 GB until it does. One addition while building: if chat is
switched to a cloud model by hand during a pause, the resume starts nothing (`result: skipped`), as
on any switch to the cloud.

## The problem, measured

- The local model is now `Qwen4-35B-A3B-MLX-4bit`: 32.1 GB model, 34.7 GB server footprint
  (`~/.codec/memory_check.json`, 11 Dec 00:10). Qwen3.6 was about 20 GB.
- Free + inactive memory (`vm_stat`, what `codec_image.free_memory_gb` reads) with it loaded:
  14.6 GB on 11 Dec, swap 7.2 of 8 GB used. A benchmark was running, so this is a low reading.
- Create image refuses below `image.min_free_gb` = 36, so every job is refused now. The last
  refusals in `~/.codec/images/`: 25 Nov (33 GB free, x3), 26 Nov (16 GB), 30 Nov (30 GB),
  9 Dec (13 GB). Most came with the smaller model loaded and would have run under part 1 below.
- What a job holds today (35 GB measured 26 Sep), from the files in `~/models/Qwen-Image-2.1`:
  text encoder (Qwen3-VL, bf16) 16.4 GB, transformer (bf16) 13.6 GB, VAE 1.3 GB on disk,
  plus about 4 GB of torch runtime and working memory. `scripts/qwen_image_run.py` loads all
  three at once (`from_pretrained(...).to("mps")`) and keeps them for the whole job, although
  the text encoder is used once, before the first step, and the pipeline runs without guidance
  (`true_cfg_scale` 1.0: one transformer pass per step).
- Job times from `job.json`: 768 px x 2 with 1 reference 276-292 s (load 24-30 s); 1024 px x 2
  636 s (load 41 s); 512 px about 46 s per image plus the load.

## Recommended plan

Two parts, built and shipped in this order. Part 1 makes the job smaller; part 2 covers the case
part 1 cannot (today's 14.6 GB is under part 1's need).

### Part 1: load in two stages (no quality change, no new package)

The runner loads the text encoder alone (`from_pretrained(path, transformer=None, vae=None)`),
encodes the prompt and the references for every image of the job, then deletes it
(`del`, `gc.collect()`, `torch.mps.empty_cache()`), and only then loads the transformer and the
VAE, which run the steps and the decode from the saved embeddings. The 4096-wide embeddings of one
prompt are a few MB. Stage 2 calls the pipeline with `encode_prompt` replaced by a function that
returns the saved tuple: in diffusers 0.41.0.dev0 `__call__` does not pass `image_pad_mask` on,
so handing it `prompt_embeds` with references raises. The reference preprocessing (one resize for
the text encoder and the VAE) is done once in stage 1 with the pipeline's own `image_processor`
and reused. VAE tiling (`enable_tiling`, present on `AutoencoderKLQwenImage21`) is turned on for
1024 px only. `qimg.py --file` gets the same order: encode every prompt, then generate.

| | today | two stages (estimate) |
|---|---|---|
| stage 1: text encoder | 35 GB, all at once | 16.4 + about 2 = about 18.5 GB |
| stage 2: transformer + VAE | (same) | 13.6 + 0.7 (bf16) + 2 to 4 = 16.5 to 18.5 GB |
| peak | 35 GB | about 19 GB |
| load time | 24-41 s | about the same (the same bytes, read one after the other) |

The runner emits one `{"stage": "memory", "part": 1|2, "gb": ...}` event per stage from
`torch.mps.driver_allocated_memory()`. After the live check (below) `min_free_gb` becomes the
measured peak plus 3 GB (about 22). That alone lets jobs run next to a model of 20 GB or less
(Qwen3.6, a cloud model), and with Qwen4 loaded it needs part 2.

Looked at and set aside: CPU or sequential offload (on Apple silicon CPU and GPU share the same
memory, so moving weights to "cpu" frees nothing); 8-bit weights through optimum-quanto (peak about
10 GB, but a new package in the image venv, no int8 matrix kernels on MPS so every layer
dequantizes, speed and quality not measured, and 10 GB beside 14.6 GB free with swap at 88% is not
a safe margin); 4-bit (bitsandbytes is CUDA only, no tested GGUF path for this transformer).
512 px is already the default (`sizes[0]`, `make_image.py`).

### Part 2: pause the local model for the job when memory is still short

In `ImageQueue._run`, when free memory is under `min_free_gb`:

1. **Pause allowed?** Only under PM2 (the Studio; on launchd, the buyer app, the job is refused as
   today: no stop verb is allowed there), only while chat runs on the local model (on a cloud model
   `restart_for_switch` would wait on the cloud host's port, as the guard found), and only when
   `image.pause_local_model` is true (default after approval) and `IMAGE_PAUSE_ENABLED` is not
   `false`. Otherwise: today's refusal.
2. **Holds.** A voice call (`~/.codec/voice_session.json`), a Vibe agent run (`live_run()`) or a
   Project agent in status `running` holds the pause; the job shows "Waiting for the voice call to
   end before pausing the local model". Unlike the memory guard it never stops the model in the
   middle of one (the guard protects the Mac; a picture can wait): after `image.pause_wait_s`
   (600) the job is refused and nothing is stopped. The same check as `codec_model_guard.holds`,
   moved to one shared helper both call.
3. **Stop.** Write `~/.codec/model_paused.json` (0600: dashboard pid, job id, start time, expected
   minutes), then, inside `codec_models._switch_lock(blocking=False)` (busy: wait and retry, a
   switch is running), call a new `codec_models.pause_local_server()`: `pm2 stop <model app>` and
   wait until `_pm2_pid` is None and the port is free, the same check as step 1 of
   `restart_server`. `restart_server` and `_pm2_pid` stay byte for byte (their SHA-256 is pinned in
   `tests/test_launchd_model_restart.py`). This is a stop, not a new restart path: the only start
   is step 5. Free memory is read again; still short: resume and refuse.
4. **Chat message.** The job's `stage` becomes `model_paused` and `public()` adds a `note` the page
   shows: "Pausing the local model for about N minutes to make the image." N = load + per-image
   time for the size from the last 5 finished jobs (defaults 512: 50 s, 768: 130 s, 1024: 300 s per
   image) + the last measured resume time (default 60 s), rounded up to minutes.
5. **Resume, always.** In the `finally` of the job (done, failed, cancelled, timed out, runner
   crash, an exception in `_run`): inside `_switch_lock(blocking=True)`, `codec_models.
   restart_for_switch()`, the switch's own path, unchanged. Then delete the marker. A failed resume
   sends one critical alert (`model_pause_resume_failed`), and with the marker gone the existing
   `codec_alerts` down-service restart takes over.
6. **While paused.** `codec_alerts` does not restart the model app and `check_system_health` does
   not report it down while a live marker exists (owner pid alive, younger than `job_timeout_s` +
   10 min); a stale marker counts as absent. `ensure_llm_available` does not switch to the cloud
   fallback (a planned pause of minutes must not spend money). `set_active` already refuses a
   local load while the image lock is held; the marker is added to `busy_message()` so the gap
   between stop and runner start is covered too. A chat, scheduler or bridge call to the local
   model gets the pause line instead of a connection error (`codec_llm`'s local-connection error
   path reads `codec_models.pause_message()`).
7. **Dashboard died mid-pause.** The runner already exits when orphaned. At dashboard start, a
   marker whose pid is not alive triggers one `restart_for_switch()` under the switch lock, then
   the marker is deleted.

### Memory math with part 1 and part 2

64 GB Mac (68.7 GB as `vm_stat` counts). Qwen4 loaded: 14.6 GB free, under the new need (about
22): pause. Paused: about 14.6 + 34.7 = 49 GB free, so the staged job (about 19 GB) runs with
about 30 GB to spare and swap can drain. Qwen3.6 or a cloud model loaded: 29 GB or more free, no
pause. The pause lasts the job plus the Qwen4 reload (measured at the live check).

## Audit lines (figures and reason codes only, no prompt, path or model id)

- `model_server_paused` (source `codec-models`): `job`, `free_gb_before`, `free_gb_after`,
  `stop_s`, `supervisor`.
- `model_server_resumed`: `result` (ok, failed), `reason` (job_end, startup_recovery), `paused_s`,
  `start_s`.
- `image_pause_held`: `reason` (voice_call, vibe_run, agent_run, switch_busy), `waited_s`; one line
  per hold, and `image_generated` gets `paused` (bool) and `peak_gb` in `extra`.

## Tests (temp dirs, fake `pm2` as in `test_launchd_model_restart.py`, no live port)

One each: enough memory, no pause; short memory, exactly `pm2 stop` then `restart_for_switch`'s
calls, in that order; resume on done, failed, cancelled, timeout, runner crash and exception;
launchd, cloud chat, kill switch and config off give today's refusal and no pm2 call; a voice call,
Vibe run or running agent holds and never stops, then refuses at `pause_wait_s`; switch lock busy
waits; `codec_alerts` and `ensure_llm_available` skip under a live marker and act under a stale one;
startup recovery restarts once; the two pinned hashes unchanged; the staged runner (fake diffusers
module) deletes the text encoder before the transformer loads and emits its memory events.
Live check, by hand, after the benchmark ends: the same 3 prompts and seeds (one with a reference,
one at 1024 px) through the old and the staged runner, images compared, peak per stage recorded in
`~/Documents/CODEC-private/live-checks/`; then one paused job with Qwen4 loaded, timing the stop,
the job and the resume.

## Rollback

`image.pause_local_model: false` (read per job) turns part 2 off at once. `image.staged: false`
runs the old one-shot load and `min_free_gb` goes back to 36; the old code path stays behind that
switch for one release. Otherwise revert the PR.

## What the owner approves

1. An image job may stop and restart `qwen3.6` on its own, with the chat note, without asking each
   time (the job is his request; "CODEC restart is Mickael's action" otherwise stands).
2. A new stop function `codec_models.pause_local_server()` (PM2 only); `restart_for_switch` stays the
   only start.
3. No pause during a voice call, a Vibe run or a running Project agent; refused after 10 minutes.
4. No cloud fallback during a pause.
5. `min_free_gb` set to the measured staged peak plus 3 GB after the live check.
