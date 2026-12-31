# Stuck memory: say it, and stop reloading the model

31 Dec 2026. The owner approved both parts ("yes build the warning and the reload stop").

## What happened

On 29 Dec, 30 copies of a small video program (Apple's frame maker, `VTFrameProcessor`) stopped
while closing. macOS shows them in state `E` ("trying to exit"); nothing can end such a program, and
the memory it locked is not given back. In that half hour the free memory of the 64 GB Mac fell from
78 % to 28 % while the chat model was asleep, and one block of 29.85 GB has been locked ever since.
macOS does not name the owner of the block; the count and the hour match the 30 programs.

With 30 GB stuck, 6 GB for macOS and 26 GB for the chat model, 62 of 64 GB were locked. The model
could not work like that: its graphics commands ran past two minutes, it exited, PM2 started it
again and it loaded its 24 GB again. Between 30 Dec 00:00 and 31 Dec 11:00 it loaded 219 times.

CODEC said "memory is tight, quitting apps helps". That was wrong: only a restart of the Mac helps.

## Part 1: the warning (codec_heartbeat.memory_check)

Every half hour the memory check also reads:

- `dead_programs`: how many programs are in state `E` (`ps -axo stat=`);
- `stuck_gb`: locked memory (`vm_stat`, "wired") minus the graphics memory in use (`ioreg`,
  `IOAccelerator`) minus 6 GB for macOS itself.

Checked on the stuck Mac: a test program that held 2 GB on the graphics chip moved both readings by
the same amount, so the difference stayed at 36.4 GB. Memory a living program holds on the graphics
chip therefore does not count as stuck.

`stuck` is `high` with at least one dead program and `stuck_gb` of 8 or more. Two readings in a row
send one alert (`alert_once`, key `memory_stuck`), with the counts only, never a program's name:

> CODEC ALERT: 31 programs on this Mac closed badly and still hold about 30 GB of memory. Quitting
> apps does not free it. Restart the Mac (Apple menu, Restart).

While the chat model is awake (5 GB or more) nothing is judged and the last count stays: Splash maps
its weights in a way the graphics reading was not checked against. The model sleeps after 15 quiet
minutes, so the next reading decides. A figure that cannot be read never alerts.

The `mem_pressure` alert gives the same advice while memory is stuck, instead of "quit apps".

## Part 2: the reload stop (scripts/start_model_server.sh)

Before it starts Splash, the launcher compares two figures:

- room: the Mac's memory minus everything locked. No app can give more than that back.
- need: the model's `size_gb` plus 12 GB for the model's working memory, macOS and the other apps.

With less room than needed it does not load the model. It looks again every 3 seconds, and after ten
looks every 30 seconds, and starts the model by itself when there is room. The first ten looks are
silent: after a normal restart the old copy needs a few seconds to give its memory back.

For the Studio's model the need is 35.7 GB. Room was 24 GB on the stuck Mac. With about
14 GB locked, as on a healthy one, it is 55 GB. The 12 GB suit this Mac; on a smaller Mac an entry
with `engine: splash` may need the switch below.

While it waits it writes `~/.codec/model_waiting.json` (0600, the two figures) at every look. A file
older than two minutes is a leftover and counts as absent. While the file is fresh:

- the service watchdog and the heartbeat's service check leave the model app alone (a restart would
  only start the same wait again);
- `codec_llm` answers a call to the local model with one plain sentence instead of a connection error;
- the owner's automatic cloud fallback (`llm_auto_fallback`, only when he set one) takes over at
  once instead of after the five minutes a loading model gets;
- the heartbeat sends one alert (key `model_waiting`) and one message when it is over.

No new restart path: the launcher waits inside the process PM2 already runs. The model guard, the
model switch and the image pause are unchanged. A switch to a local model without room still takes
its full five minutes before it goes back to the previous model.

Only the Splash branch waits. The mlx-vlm branch, which every buyer's Mac uses, starts exactly as
before. A figure that cannot be read, or an entry without `size_gb`, never waits.

## Switch off

`config.json`: `"model_wait_for_room": false`, then restart the model app. The warning only reads.

## Tests

`tests/test_memory_stuck.py`: the readings with the real outputs of the stuck Mac, two readings
before an alert, awake model, unreadable figures, the launcher waiting and then starting (fake
`vm_stat`, `sysctl` and `splash`), a stop during the wait, the switch, and each caller of the
waiting file. Nothing touches `~/.codec`, a live port or PM2.

## Rollback

Revert the commit and restart `codec-dashboard`, `codec-service-watchdog` and the model app.
