# Claude Code sessions on Remote Control, by name

## Why sessions lose Remote Control

Measured in the desktop app's log and session records (17 Dec 2026):

- The app's default for new sessions ("Remote Control on") was already on. No setting is missing.
- A link lives in the session's process. When the app restarts, for example after an update, it starts and
  reconnects at most 8 of the sessions that had it (`marked_count 13, attempted_count 8,
  stopped_by_limit true`). The limit is the app's, not a setting. The others stay off until they get a message.
- Opening such a session starts its process and does not reconnect it.

## What can turn it on

Only the app: the switch in the session, `/remote-control` typed in it, or the `set_remote_control` tool the app gives
to a Claude session. There is no command, link or AppleScript for it. Typing into the app from outside was tried and
dropped: macOS gives no window contents while the screen is locked, which is when the owner is on his phone. The tool
works with the screen locked, for a session that was linked before.

## Design

**Skill `claude_remote`** ("put the image and video session on remote control"), from voice, chat and the bridges, never over
MCP. It matches the spoken words with the titles in the app's session records (earlier titles too, archived sessions never,
the newest when several share a title) and asks back when two titles fit equally. It writes the session's id and the time
to `~/.codec/claude_remote.json`, opens the session in the background and waits up to 40 s for a process that has the link
(`bridgeSessionId` in `~/.claude/sessions/<pid>.json`). It says "on" only when it has seen that, and never turns it off.

**Keeper.** A Claude session in the app serves the requests, with three commands of the same file:

- `due` prints the open requests, then the sessions that should be on and are not: the owner had Remote Control on, used
  them in the last 7 days, not archived, not started from the phone, not a scheduled run.
- `start <id> ...` opens sessions and waits until each one's process runs; the app refuses Remote Control before that.
- `wait` sleeps until a session is asked for, prints it and ends. Each request is printed once, so a refused one
  does not end every new `wait` at once; it stays open for the next `due`. A newer `wait` replaces an older one.

A scheduled task in the app runs the keeper: turn on what is `due`, then leave `wait` running in the background and serve what
it prints. That restores the sessions the app's limit of 8 left out and serves the skill within seconds. When no keeper
is running, the request stays in the file for the next run (dropped after a day) and the skill says so.

## Limits

- The record files and the process files are the app's own format. If an update changes them, the skill finds no session or never
  sees the link, and says that; it changes nothing in them.
- A session that never had Remote Control needs the owner's click in the app's own box the first time.
- Turning Remote Control off and on again makes a new link: a phone still showing the session under the old one says "offline" and
  has to open it again from the list. Never switch a session off to test this.
- A scheduled run may use the app's switch only after the owner approved that tool for the task, once, in the app. Until then the
  app refuses ("needs a person's approval").
- Each keeper run is a small Claude session and uses the owner's plan.
