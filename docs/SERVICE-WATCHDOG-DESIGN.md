# Service watchdog: restart a local service that stopped answering

## What and why

The owner asked for a watchdog over the local model services, PM2 restart policies, a heartbeat on
the MCP bridge and a check inside the skills (17 Dec 2026). Two of those existed already: every PM2
app has `autorestart`, with a cap or an exponential backoff, and the heartbeat probes the services
every 30 minutes (`codec_alerts`). What was missing is the case PM2 cannot see, a process that is
still there but no longer serves its port, noticed within a minute instead of half an hour.

## The real ports (no port changes)

| Port | PM2 app | Serves | Checked |
|---|---|---|---|
| 8083 | `qwen3.6` | chat and vision, one server | every 60 s, `GET /health` |
| 8084 | `whisper-stt` | speech recognition | every 60 s, `GET /` |
| 8085 | `kokoro-82m` | speech | every 60 s, `GET /v1/models` |
| 8091 | `codec-mcp-http` | the MCP bridge | every 10 s, `GET /metrics` |
| 8087 | none | UI-TARS, starts on demand and stops itself | never |

Nothing runs on 8081 or 8082; those belonged to the layout before the chat and vision servers were
merged. The URLs come from `config.json`; a service whose URL is empty or not on this Mac is skipped.

## Rules

`codec_service_watchdog.py`, PM2 app `codec-service-watchdog` (the name `codec-watchdog` is taken by
the memory guard).

1. **Dead** means the port refuses connections. Only then is a model service restarted, with a plain
   `pm2 restart <app>`.
2. **Slow** means the port is open and nothing answers in 5 s. A model reading a long prompt looks
   like this, and a restart would kill the answer in progress: the owner gets one alert after 10
   minutes, nothing is restarted.
3. **The MCP bridge** is restarted when dead, or after 60 s of silence on an open port: its event
   loop is never busy with a model. "Reconnect" is this restart. The bridge is a server: claude.ai and
   the other apps connect to it and open a new session by themselves once it is back; their sign-in
   is on disk and survives.
4. **Left alone:** an app the owner stopped, one that started less than 5 minutes ago, one PM2 does
   not know, any Mac where PM2 is not the supervisor, and the model server while an image job has it
   paused or a model switch is running.
5. **At most 3 restarts an hour** per app, counted across processes, then one critical alert.
6. One restart at a time on the Mac (`~/.codec/service_watchdog.lock`).

Each attempt writes one log line (`port 8084 (whisper-stt) down: pm2 restart restarted`) and one audit
event, `service_watchdog_restart`.

## In the skills

`codec_service_watchdog.ensure_up("llm" | "stt" | "tts")` checks the port, restarts the service under the
same rules if it is dead, waits 3 s and checks once more. It returns None (go ahead) or one sentence
for the owner. Used by `translate` and `screenshot_text` (model) and by `timer` and `tts_say` (speech,
which still fall back to the macOS voice). The model takes about 15 s to load, so after a restart the skill
normally says that it is starting again instead of waiting. A failure inside the check never blocks the skill.

`create_skill`, `skill_forge` and `fact_extract` are not changed: they report an empty model answer already,
and the watchdog covers the restart within a minute.

Found on the way: `screenshot_text` named a fixed model id the server does not hold, which a pinned server
refuses. It now names the model the server holds.

## Switches, buyers, rollback

`SERVICE_WATCHDOG_ENABLED=false` checks and restarts nothing, in the daemon and in the skills; the test suite sets it.
The app is in `DEV_ONLY` of `build_app.sh`: on a buyer Mac launchd restarts the services. Rollback: delete the PM2
app; the skills' check can stay.

## Limits

- The watchdog runs under PM2, so it does not survive PM2 itself.
- A server that accepts connections and answers its health check but fails on real requests is not seen.
