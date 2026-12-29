<p align="center">
  <img src="https://i.imgur.com/RbrQ7Bt.png" alt="Sovereign AI Workstation" width="280"/>
</p>

<h1 align="center">Sovereign AI Workstation</h1>
<p align="center"><strong>The open-source AI workstation for macOS, powered by CODEC</strong></p>
<p align="center"><em>Your voice. Your computer. Your rules.</em></p>
<p align="center">
  <a href="https://avadigital.ai">avadigital.ai</a> · <a href="https://opencodec.org">opencodec.org</a> · <a href="#quick-start">Get Started</a> · <a href="#support-the-project">Support</a> · <a href="#professional-setup">Enterprise</a>
</p>

<p align="center">
  <strong>CODEC turns a Mac into a voice-controlled AI workstation that runs 100% on your machine.</strong><br/>
  Speak. See the screen. Click anywhere by voice. Run agent crews. Plug into Claude, Cursor, or VS&nbsp;Code as an MCP server — and let them drive your Mac back.<br/>
  <em>Open source · MIT · no cloud required.</em>
</p>

<p align="center">
  <a href="https://github.com/AVADSA25/codec/actions/workflows/ci.yml"><img src="https://github.com/AVADSA25/codec/actions/workflows/ci.yml/badge.svg" alt="CI"/></a>
  <a href="https://github.com/AVADSA25/codec/discussions"><img src="https://img.shields.io/badge/community-Discussions-7057ff?style=flat-square&logo=github" alt="GitHub Discussions"/></a>
  <a href="FEATURES.md"><img src="https://img.shields.io/badge/features-370-blue?style=flat-square" alt="370 Features"/></a>
  <img src="https://img.shields.io/badge/skills-94-orange?style=flat-square" alt="94 Skills"/>
  <img src="https://img.shields.io/badge/tests-2000+-green?style=flat-square" alt="2,000+ Tests"/>
  <img src="https://img.shields.io/badge/lines-52K+-purple?style=flat-square" alt="52K+ Lines"/>
  <img src="https://img.shields.io/badge/license-MIT-brightgreen?style=flat-square" alt="MIT License"/>
  <img src="https://img.shields.io/badge/engine-CODEC%20v3.5-d97757?style=flat-square" alt="Engine: CODEC v3.5"/>
</p>

---

<p align="center">
  <a href="https://www.youtube.com/watch?v=OEXxvxA0_AE">
    <img src="https://img.youtube.com/vi/OEXxvxA0_AE/maxresdefault.jpg" alt="Sovereign AI Workstation Demo" width="660"/>
  </a>
  <br/>
  <em>Watch the full demo</em>
</p>

---

## What This Is

**Sovereign AI Workstation** turns a Mac into a voice-controlled AI workstation that you fully own. Give it a brain (any LLM — local or cloud), ears (Whisper), a voice (Kokoro), and eyes (a vision model). The rest is Python.

It listens, sees the screen, speaks back, controls apps, writes code, drafts messages, manages Google Workspace — and when it doesn't know how to do something, it writes its own plugin and learns.

No cloud dependency. No data leaving the machine unless you choose. No subscription on the open-source build. MIT licensed.

> **Sovereign AI Workstation** is the product brand. **CODEC** (v3.5) is the open-source engine that powers it — the codename you'll see in code paths, skill registries, the `codec_*` PM2 services, and the `~/.codec/` config directory. *Sovereign AI Workstation* is what you ship; *CODEC* is what you ship with. Same way iPhone runs on Darwin, or Tesla Model S runs on Roadster components — one is the product, the other is the engine.

---

## Why CODEC, not the alternatives

CODEC's moat is the *combination* — local-first **and** voice **and** MCP-as-a-server **and** self-writing skills **and** a zero-dependency agent runtime. No single competitor has all five.

- **Open Interpreter / Aider write code in a terminal. CODEC controls the whole Mac by voice** — including your IDE, your browser, your apps. The terminal is one surface; CODEC drives all of them.
- **Cursor and Claude Desktop talk to LLMs. CODEC turns your Mac into a tool the LLM can use** — over MCP. Claude (or Cursor, or VS Code) gets your screen, your apps, your 94 skills, and your memory. CODEC is both an MCP *client* and an MCP *server*, so two CODECs can even peer — agent-to-agent — on the open protocol Anthropic standardized.
- **CrewAI / LangChain orchestrate. CODEC orchestrates _and_ executes on your hardware** — with a ~795-line multi-agent runtime that has zero dependency on either framework.

And all of it runs on *your* machine: no data leaves unless you ask for something that needs the network, such as a cloud model or a web search ([`PRIVACY.md`](PRIVACY.md) lists every request, including the update check).

---

## 7 Products. One System.

| # | Product | What It Does |
|:-:|---|---|
| 1 | **CODEC Core** | Voice command layer + vision mouse control — 94 skills, screen clicks by voice |
| 2 | **CODEC Dictate** | Hold, speak, paste — hands-free F5 live typing at cursor, draft refinement, floating overlays |
| 3 | **CODEC Instant** | Right-click → 8 AI services system-wide — proofread, translate, reply, explain |
| 4 | **CODEC Chat** | 250K-context conversational AI + 12 autonomous agent crews |
| 5 | **CODEC Vibe** | Browser IDE with Monaco editor + live preview — new skills land through a human-review approval flow |
| 6 | **CODEC Voice** | Real-time voice calls with interrupt detection, screen analysis mid-call |
| 7 | **CODEC Overview** | Dashboard + Cortex nerve center + full audit trail — accessible from any device |

---

### 1. CODEC Core — The Command Layer

Always-on voice assistant. Say *"Hey CODEC"* or press F13 to activate. F18 for voice commands. F16 for text input.

94 skills fire instantly: Google Calendar, Gmail, Drive, Docs, Sheets, Tasks, Keep, Chrome automation, web search, Hue lights, timers, Spotify, clipboard, terminal commands, PM2 control, and more. Most skills bypass the LLM entirely — direct action, zero latency. Skills are matched by trigger specificity — longer, more specific triggers always win over generic ones.

**Vision Mouse Control — See & Click**

No other open-source voice assistant does this. Say *"Hey CODEC, click the Submit button"* — CODEC screenshots the screen, sends it to a local UI-specialist vision model (UI-TARS), gets back pixel coordinates, and moves the mouse to click. Fully voice-controlled. Works on any app. No accessibility API required — pure vision.

| Step | What happens | Speed |
|---|---|---|
| 1 | Whisper transcribes voice command | ~2s |
| 2 | Target extracted from natural speech | instant |
| 3 | Screenshot captured and downscaled | instant |
| 4 | UI-TARS locates the element by pixel coordinates | ~4s |
| 5 | pyautogui moves cursor and clicks | instant |

*"I'm on Cloudflare and can't find the SSL button — click it for me."* That works. CODEC strips the conversational noise, extracts "SSL button", and finds it on screen.

### 2. CODEC Dictate — Hold, Speak, Paste

Hold Cmd+R. Say what you mean. Release. Text appears wherever the cursor is. Tap **F5** for hands-free live typing — words appear at the cursor in real-time as you speak, continuously, with a visible `LIVE · press F5 to stop` pill top-center. Tap F5 again to stop.

If CODEC detects a message draft, it refines through the LLM — grammar fixed, tone polished, meaning preserved. Works in every app on macOS. A free, open-source SuperWhisper replacement that runs entirely local.

Native floating overlays: orange-bordered recording panel with pulsing red dot, blue processing indicator, red live-typing pill. Pipelined producer/consumer recording ensures zero audio is dropped between chunks. Paste via CGEventPost keeps focus in your clicked field (no URL-bar hijack). English-pinned Whisper prevents auto-translation. Built-in hallucination filter blocks Whisper noise artifacts. atexit + SIGTERM cleanup prevents orphaned subprocesses.

### 3. CODEC Instant — One Right-Click

Select any text, anywhere. Right-click. Eight AI services system-wide: Proofread, Elevate, Explain, Translate, Reply (with `:tone` syntax), Prompt, Read Aloud, Save. Powered by the local LLM.

### 4. CODEC Chat — 250K Context + 12 Agent Crews + Drop-a-Project Autonomy

Full conversational AI. Long context. File uploads (drag-and-drop). Image analysis via vision model. Web search. Persistent conversation history with sidebar. Edit and re-send messages. Regenerate responses.

Voice input via continuous microphone with stop button. Streaming responses with typing and thinking indicators.

**Four modes** in the chat composer: **Chat / Think / Agents / Project**. The first three live here — Project mode is documented within [§4 CODEC Chat](#4-codec-chat--250k-context--12-agent-crews--drop-a-project-autonomy) since it runs autonomously on a dedicated daemon for hours rather than turn-by-turn in the chat thread.

Plus 12 autonomous agent crews — not single prompts, full multi-step workflows. Say *"research the latest AI agent frameworks and write a report."* Minutes later there's a formatted Google Doc in Drive with sources, images, and recommendations.

| Crew | Output |
|---|---|
| Deep Research | 10,000-word illustrated report → Google Docs |
| Daily Briefing | Morning news + calendar → Google Docs |
| Competitor Analysis | SWOT + positioning → Google Docs |
| Trip Planner | Full itinerary → Google Docs |
| Email Handler | Triage inbox, draft replies |
| Social Media | Posts for Twitter, LinkedIn, Instagram |
| Code Review | Bugs + security + clean code |
| Data Analysis | Trends + insights report |
| Content Writer | Blog posts, articles, copy |
| Meeting Summarizer | Action items from transcripts |
| Invoice Generator | Professional invoices |
| Custom Agent | Define your own role, tools, task |

Schedule any crew: *"Run competitor analysis every Monday at 9am"*

The multi-agent framework is under 800 lines. Zero dependencies. No CrewAI. No LangChain. 7 built-in tools including web search, file operations, Google Docs, image generation, and vision.

**Phase 3 substrate** (autonomous agents) reuses Phase 1+2 components: unified audit envelope (Step 1), plugin lifecycle hooks (Step 2), AskUser + strict-consent + step budget (Step 3), continuous observation loop (Step 5), trigger system (Step 6), end-of-day shift report (Step 7). Per-agent state at `~/.codec/agents/<id>/`. Global allowlist tier at `~/.codec/agent_global_grants.json`. 17 new audit events. See `docs/PHASE3-COMPLETE.md` for the full sign-off.

### 5. CODEC Vibe — AI Coding IDE

Split-screen in the browser. Monaco editor on the left (same engine as VS Code, v0.57.0, served from the repo). AI chat on the right. Describe what's needed — CODEC writes it, click Apply, run it, live preview in browser.

New skills land through the human-review approval flow (`/api/skill/review` → `/api/skill/approve`) — staged, previewed, then written to disk only after explicit operator approval. Defense in depth pairs with the load-time AST gate in `SkillRegistry.load`. DOMPurify sanitization on all rendered content.

### 6. CODEC Voice — Live Voice Calls

Real-time voice-to-voice conversations with the AI. WebSocket pipeline with auto-reconnect (exponential backoff), heartbeat keepalive, and interrupt detection — no Pipecat, no external dependencies.

Call CODEC from a phone, talk naturally, and mid-call say *"check my screen"* — it takes a screenshot, analyzes it, and speaks the result back. Interrupt-safe: if you speak while vision is processing, it stops immediately instead of playing stale results. Voice Replies toggle (ON/OFF) persists across all pages. TTS dedup guard prevents duplicate audio playback.

Full transcript saved to memory. Every conversation becomes searchable context for future sessions. VAD thresholds (silence, duration, echo cooldown) fully configurable via `config.json`.

### 7. CODEC Overview — Dashboard, Cortex & Audit

Private dashboard accessible from any device, anywhere. Cloudflare Tunnel or Tailscale VPN — no port forwarding, no third-party relay. 135+ API endpoints. Send commands, view the screen, launch voice calls, manage agents — all from a browser. Installable as a PWA on mobile and desktop.

**Cortex — System Nerve Center**
Visual command center showing all 7 CODEC products in an interactive grid. Neural network SVG map, real-time activity feed, searchable skills panel, and detailed event log viewer. The single-pane-of-glass view of the entire system.

**Audit — Full Event Trail**
CODEC logs skill runs, tool calls, consent answers, security refusals, scheduled jobs and agent steps (it is not a network log: model calls have no line of their own). The Audit view sorts them into 16 categories: command, skill, llm, auth, error, scheduled, voice, vision, tts, stt, system, security, hotkey, screenshot, config, draft. Filterable by category pills, searchable, with colored timeline dots and expandable event details. JSON-line storage, every line HMAC-signed, a new file each day and 30 days kept. Default 24h time range with 1h/6h/24h/7d quick filters.

### Project mode (part of CODEC Overview) — Drop-a-Project Autonomy

Where Chat answers, Project **builds**. Type a project description like *"Build me a Telegram bot that monitors Marbella property listings under €500k"* or *"Watch EUR/USD intraday vol and ping me when 30-min realized vol crosses 0.4%"*, hit send, and a dedicated PM2 daemon (`codec-agent-runner`) executes for hours without supervision — writing files, running commands, calling skills, hitting APIs, until the project is done or it asks you a question.

This isn't "an LLM with bash access." It's the full Phase-3 autonomous-agent substrate: planning, permission gating, persistence, observation, multi-agent concurrency, and a structured intervention protocol. It went through 10 numbered steps and 5 numbered architectural reviews to ship.

**How it works:**

1. **Draft phase.** You type the project description in Chat → **Project** mode. Local Qwen-3.6 reads it and drafts a structured plan as JSON: `goal`, `success_criteria`, `phases`, plus an explicit **permission manifest** declaring which skills it will use, which file paths it will write to, which network domains it will hit, and which destructive operations (delete, force-push) it intends to perform. You see the full plan + manifest before anything runs.
2. **Approval phase.** You approve once. The plan is hashed and pinned — any tampering after approval is detected and refuses to execute (`plan_hash` mismatch).
3. **Execution phase.** `codec-agent-runner` (PM2 daemon, autorestart) picks up the approved plan and runs it autonomously: Qwen ↔ skill loops, permission-gated at every step, with `AskUserQuestion` available for the rare moments the agent genuinely needs you. Long-running agents resume cleanly after machine restart — state persists to `~/.codec/agents/<id>/`.
4. **Intervention phase (optional).** Status pills above the chat input show every running agent live — `running / paused / blocked_on_permission / blocked_on_question / done / failed`. Inline **Approve / Pause / Resume / Abort** buttons. Updates post back into the chat thread as the agent reports progress. You can have **up to 3 agents** running concurrently.

**Phase-3 substrate components** (all live, all wired together):

| Component | What it does |
|---|---|
| **Unified audit envelope** (Step 1) | 17 new event types — every plan-draft, approval, action, permission grant, intervention is JSON-logged |
| **Plugin lifecycle hooks** (Step 2) | Skills can register pre-action/post-action hooks; the runner respects them |
| **AskUserQuestion + strict-consent + step budget** (Step 3) | Agents can pause to ask multiple-choice questions with strict consent gates on destructive ops |
| **Plan persistence** (Step 4) | Every draft, approval, and revision saved — replay history, audit trail |
| **Continuous observation loop** (Step 5) | Agent watches its own progress, detects stuck states, escalates |
| **Trigger system** (Step 6) | External signals (file changes, schedule fires, etc.) can wake agents |
| **End-of-day shift report** (Step 7) | Daily summary of what every agent did, surfaced in the dashboard |
| **Agent planner** (Step 8, `codec_agent_plan.py`) | Qwen-driven plan drafting with permission manifest extraction |
| **Agent runner** (Step 9, `codec_agent_runner.py`) | The PM2 daemon — execution loop, permission enforcement, plan-hash check, multi-agent concurrency |
| **Agent messaging** (Step 9, `codec_agent_messaging.py`) | Reply-queue plumbing — feeds approvals/answers/aborts back into the agent's next turn |

**Permission tiers — two levels of trust:**

- **Per-agent grants.** Each agent has its own permission manifest — only the skills, paths, and domains it explicitly listed at draft time. Anything else triggers a `blocked_on_permission` pause for user approval.
- **Global allowlist** at `~/.codec/agent_global_grants.json` — anything in here is auto-approved for *every* agent. Default ships with read-only access to `~/codec-repo/**` only; you opt in to more.

**Where the state lives:**

```
~/.codec/agents/<agent_id>/
├── plan.json              — the approved plan + manifest + plan_hash
├── state.json             — current phase, step index, in-flight action
├── messages.jsonl         — full conversation history
├── audit.jsonl            — per-agent audit trail (subset of global audit)
└── workspace/             — sandbox the agent writes into
~/.codec/agent_global_grants.json   — global allowlist
~/.codec/audit.log                  — global audit with agent_runner events
```

Try: *"Spec out a new sales tool for tracking Marbella forex prop firms, draft the schema, scaffold a FastAPI service, write 5 example records into a SQLite DB, expose `/leads` and `/leads/{id}` endpoints, then write a README."* CODEC drafts a 4-phase plan with file-write paths, you approve, and an hour later you have a working service.

### iMessage & Telegram

CODEC is already accessible from any device via its dashboard (Cloudflare Tunnel or Tailscale). iMessage and Telegram are additional interfaces for users who prefer messaging.

iMessage reads the macOS Messages DB, watches for *"Hey CODEC"* or *"Good morning"*, and replies via AppleScript. Telegram uses Bot API long polling — no trigger needed in DMs. Both share the same LLM, skills, and conversation memory as the desktop.

**Daily Briefing** — say "Good morning" and receive a full morning report: Google Calendar events, weather, crypto markets, Top 10 ranked news from 9 RSS sources, inbox count, pending tasks, and a quote. On Telegram, this also includes an 80-second voice note. For deeper analysis, say "full report" to trigger the multi-agent Deep Research crew (same as CODEC Chat) — outputs to Google Docs.

<p align="center">
  <img src="assets/imessage-daily-briefing.jpg" alt="CODEC Daily Briefing — iMessage" width="480"/>
  <br/>
  <em>Daily Briefing via iMessage — calendar, markets, ranked news, all generated locally</em>
</p>

Three smart agents ship built-in: Daily Briefing, Restaurant Decider (location-aware dining), and Accountability Coach (goal tracking). Both services run as PM2 processes with auto-restart.

---

## Screenshots

<p align="center">
  <img src="docs/screenshots/quick-chat.png" alt="Quick Chat" width="720"/><br/>
  <em>Chat — ask anything, drag & drop files, full conversation history</em>
</p>

<p align="center">
  <img src="docs/screenshots/chat-analysis.png" alt="Chat with File Analysis" width="720"/><br/>
  <em>Deep Chat — upload files, select agents, get structured analysis</em>
</p>

<p align="center">
  <img src="docs/screenshots/voice-call.png" alt="Voice Call" width="720"/><br/>
  <em>Voice Call — real-time conversation with live transcript</em>
</p>

<p align="center">
  <img src="docs/screenshots/vibe-code.png" alt="Vibe Code" width="720"/><br/>
  <em>Vibe Code — describe what you want, get working code with live preview</em>
</p>

<p align="center">
  <img src="docs/screenshots/deep-research.png" alt="Deep Research Report" width="720"/><br/>
  <em>Deep Research — multi-agent reports delivered to Google Docs</em>
</p>

<p align="center">
  <img src="docs/screenshots/tasks.png" alt="Tasks & Schedules" width="720"/><br/>
  <em>Scheduled automations — morning briefings, competitor analysis, on cron</em>
</p>

<details>
<summary><strong>More screenshots</strong></summary>
<br/>
<p align="center">
  <img src="docs/screenshots/settings.png" alt="Settings" width="720"/><br/>
  <em>Settings — LLM, TTS, STT, hotkeys, wake word configuration</em>
</p>
<p align="center">
  <img src="docs/screenshots/agent-options.png" alt="Agent Options" width="420"/><br/>
  <em>12 specialized agent crews</em>
</p>
<p align="center">
  <img src="docs/screenshots/login-auth.png" alt="Authentication" width="320"/><br/>
  <em>Touch ID + PIN + 2FA authentication</em>
</p>
<p align="center">
  <img src="docs/screenshots/right-click-menu.png" alt="Right-Click Menu" width="300"/><br/>
  <em>Right-click integration — CODEC in every app</em>
</p>
<p align="center">
  <img src="docs/screenshots/terminal.png" alt="Terminal" width="400"/><br/>
  <em>94 skills loaded at startup</em>
</p>
<p align="center">
  <img src="docs/screenshots/cortex.png" alt="Cortex Neural Map" width="720"/><br/>
  <em>Cortex — neural map with 28 nodes across 7 zones, live activity feed, config panel</em>
</p>
</details>

---

## What Makes CODEC Different

| Capability | CODEC | Siri / Alexa / Google | ChatGPT / Claude |
|---|---|---|---|
| Controls the computer | Full macOS control | Limited smart home | No |
| Reads the screen | Vision model | No | No |
| Clicks UI elements by voice | Vision + mouse control | No | No (Cloud Computer Use only) |
| Runs 100% local | Yes — all models on device | No | No |
| Voice-to-voice calls | WebSocket, real-time | Yes but cloud | Yes but cloud |
| Multi-agent workflows | 12 crews, local LLM | No | Limited |
| Right-click AI services | 8 system-wide services | No | No |
| Writes its own plugins | Yes, via review-and-approve flow | No | No |
| Hands-free live typing at cursor | Dictate F5 | No | No |
| Process watchdog | Flags stuck CODEC processes (kills them if you opt in) | No | No |
| Full audit trail | 16 event categories | No | No |
| iMessage + Telegram | Daily Briefing, smart agents, voice notes | No | No |
| Open source | MIT | No | No |

**What CODEC replaced with native code:**

| Before | After (CODEC Product) |
|---|---|
| Pipecat | **Voice** — own WebSocket pipeline |
| CrewAI + LangChain | **Chat** — 795-line agent framework, zero dependencies |
| SuperWhisper / Apple Dictation | **Dictate** — free, open source, F5 hands-free live typing, 100% local |
| Cursor / Windsurf | **Vibe** — Monaco + AI + review-gated skill creation |
| Google Assistant / Siri | **Core** — actually controls the computer |
| Grammarly | **Instant** — right-click services via local LLM |
| ChatGPT | **Chat** — 250K context, fully local |
| Cloud LLM APIs | Local stack (Qwen + Whisper + Kokoro + Vision) |
| Vector databases | FTS5 SQLite (simpler, faster, private) |
| Datadog / Sentry | **Overview** — dashboard + cortex + 16-category audit |

**External services:** DuckDuckGo (or Serper) for web search when you ask for one. Cloudflare free tier for the tunnel (or Tailscale). GitHub for the update check. Google, Telegram and cloud models only if you connect them. The models run on local hardware; [`PRIVACY.md`](PRIVACY.md) lists every outbound request.

---

## Architecture

CODEC is **not a monolith.** It runs as a swarm of small Python processes supervised by PM2 — each with one responsibility, each killable without breaking the others. Services coordinate through atomic JSON writes (`~/.codec/*.json`) and localhost HTTP, never a shared in-memory bus.

```mermaid
graph LR
    U["You<br/>voice · hotkeys · PWA · iMessage/Telegram"] --> V["open-codec<br/>wake-word · vision · dispatch"]
    U --> D["codec-dashboard<br/>FastAPI :8090 · chat/audit/UI"]
    C["Claude · Cursor · VS Code"] -->|MCP + OAuth 2.1| M["codec-mcp-http<br/>:8091"]
    V --> CORE["Engine<br/>skills · agents · memory · hooks · audit"]
    D --> CORE
    M --> CORE
    OBS["codec-observer · autopilot<br/>agent-runner · heartbeat"] --> CORE
    CORE --> S[("~/.codec/<br/>SQLite · audit.log · agent state")]
```

- **Inbound stays private** — the only inbound surface is the PWA over a Cloudflare Zero Trust tunnel (or Tailscale). Outbound bridges (Gmail, iMessage, Telegram) are user-owned.
- **Every privileged action is gated and audited** — file/process/network access goes through a sandbox + consent gate and lands in an HMAC-signed `~/.codec/audit.log`.
- **The LLM is swappable** — local Qwen by default; any OpenAI-compatible endpoint (or the paid cloud tier) drops in without touching the skill catalog.

Full runtime topology, process table, and data-flow diagrams: **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)**.

---

## Quick Start

```bash
git clone https://github.com/AVADSA25/codec.git
cd codec
./install.sh
```

The setup wizard handles everything in 9 steps: LLM, voice, vision, hotkeys, Google OAuth, remote access, and more.

**Requirements:**
- macOS 14 (Sonoma) or later
- Python 3.10+
- An LLM (Ollama, LM Studio, MLX, or any OpenAI-compatible API)
- Whisper for voice input, Kokoro for voice output, a vision model for screen reading

### Windows (preview)

CODEC runs on Windows 11 too (Intel, AMD or Arm processor), without administrator rights and without WSL. Windows 10 is not supported.

- **Works now:** chat, memory, Notes, schedules, Projects, voice, hotkeys, dictation, browser control, screenshots, and the skills that need no Mac program. Tested on GitHub's Windows machines, not yet on a real laptop.
- **Comes later:** running code.
- **You need a model:** [Ollama](https://ollama.com) on the PC, the address and key of an OpenAI-compatible service, or, with 16 GB of memory, CODEC's own small model (3 GB download, slow without a graphics card).

**Install**

1. Get CODEC. As a ZIP: **Code > Download ZIP** on this page, then right-click the file and choose **Extract All**. With git: `git clone https://github.com/AVADSA25/codec.git`. CODEC runs from that folder, so put it where it can stay, inside your own user folder: in `C:\` or on a second drive other accounts of the PC could change its files, and the installer refuses.
2. Open the folder, right-click an empty spot, choose **Open in Terminal** and run:

```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

By default Windows runs no PowerShell scripts. `-ExecutionPolicy Bypass` allows this one start only and changes no setting.

The script downloads Python for CODEC alone (22 MB) and the packages, asks for the model and a login, adds CODEC and Stop CODEC to the Start menu, opens http://127.0.0.1:8090 and lets CODEC start when you sign in.

**Other people use this PC?** Choose a PIN when the script asks. Without a login every account of the PC can open CODEC's page while you are signed in.

**Update:** run the same line again. A folder from git fetches the new version itself; over a folder from a ZIP, unpack the new ZIP first.

**Later**, in the same folder:

```powershell
& "$env:USERPROFILE\.codec\python\python.exe" setup_codec.py                          # ask for the model and the login again
& "$env:USERPROFILE\.codec\python\python.exe" codec_win_supervisor.py autostart off   # do not start when I sign in ("on" brings it back)
& "$env:USERPROFILE\.codec\python\python.exe" codec_win_supervisor.py quit            # stop CODEC until I open it again
```

**Your data** (settings, memory, notes, logs) is in the folder `.codec` in your user folder. Files CODEC saves in Documents or on the Desktop also go to OneDrive when Windows keeps those folders there. **To remove CODEC**, run the last two lines above, then delete CODEC's folder, its two Start menu entries, `.codec`, and `AppData\Local\CODEC` in your user folder (CODEC's own browser window with its sign-ins). That deletes your data for good.

If **Smart App Control** is on (Windows Security > App & browser control), Windows may block CODEC, because its programs carry no signature. CODEC does not change that setting.

---

## Supported LLMs

| Model | How to run |
|---|---|
| **Qwen 3.6 35B** (recommended) | `mlx-lm.server --model mlx-community/Qwen3.6-35B-A3B-4bit` |
| **Llama 3.3 70B** | `mlx-lm.server --model mlx-community/Llama-3.3-70B-Instruct-4bit` |
| **Mistral 24B** | `mlx-lm.server --model mlx-community/Mistral-Small-3.1-24B-Instruct-2503-4bit` |
| **Gemma 3 27B** | `mlx-lm.server --model mlx-community/gemma-3-27b-it-4bit` |
| **GPT-4o** (cloud) | `"llm_url": "https://api.openai.com/v1"` |
| **Claude** (cloud) | OpenAI-compatible proxy |
| **Ollama** (any model) | `"llm_url": "http://localhost:11434/v1"` |

Configure in `~/.codec/config.json`:
```json
{
  "llm_url": "http://localhost:8083/v1",
  "model": "mlx-community/Qwen3.6-35B-A3B-4bit"
}
```

---

## Keyboard Shortcuts

| Key | Action |
|---|---|
| F13 | Toggle CODEC ON/OFF |
| F18 (hold) | Record voice → release to send |
| F18 (double-tap) | PTT Lock — hands-free recording |
| F16 | Text input dialog |
| Cmd+R (hold) | Dictate — hold, speak, release to paste |
| F5 | Hands-free live typing — words stream to cursor in real-time; F5 again to stop |
| `* *` | Screenshot + AI analysis |
| `+ +` | Document mode |
| Camera icon | Live webcam PIP — drag around, snapshot anytime |
| Select text → right-click | 8 AI services in context menu |

**Laptop (F1-F12):** F5 = toggle, F8 = voice, F9 = text input. Run `python3 setup_codec.py` → select "Laptop / Compact" in Step 4.

Custom shortcuts in `~/.codec/config.json`. Restart after changes: `pm2 restart open-codec`

---

## Privacy & Security

**6-layer security stack:**

| Layer | Protection |
|---|---|
| Network | Cloudflare Zero Trust tunnel or Tailscale VPN, CORS restricted origins with explicit header whitelist |
| Auth | Touch ID + PIN + TOTP 2FA, timing-safe token comparison, brute-force rate limiting |
| Encryption | AES-256-GCM + ECDH P-256 key exchange, per-session keys, key persistence across restarts |
| Execution | Subprocess isolation, resource limits (512MB RAM, 120s CPU), 46+ dangerous command patterns, human review gate |
| Data | Local SQLite with WAL, parameterized queries, FTS5 full-text search with injection prevention — searchable, private, yours |
| Audit | HMAC-signed JSON-line log of tool calls, consent answers and security refusals, secrets redacted, a new file each day, 30 days kept, 16 filter categories |

Every conversation is stored locally in SQLite with FTS5 full-text search. No cloud sync. No analytics SDK, no crash reporter, no usage reporting. Two requests go out on their own: the update check (GitHub, while the dashboard page is open) and, on the paid app only, the licence public key (AVA Digital). **See [`PRIVACY.md`](PRIVACY.md)** for the plain-English breakdown — what stays local, every request that goes outbound and when, and the controls you have over both.

**Pilot subsystem hardening (v3.1, now parked).** The browser-automation pillar went through a dedicated adversarial security audit (15 findings, remediated PP-1…PP-12): per-request token auth + loopback-only bind, an AST safety gate at skill-approval time, prompt-injection fencing of untrusted page content, SSRF/scheme guards on navigation, destructive-action default-deny on replay, secret redaction in traces, randomized CDP debug port, and a forensic audit trail. 67 security tests cover it.

**Enterprise quality bar.** Single-source-of-truth versioning (the `VERSION` file ← CHANGELOG, CI-pinned), a `ruff` lint gate in CI, 1,300+ tests including dedicated security suites, and reproducible packaging via `pyproject.toml`. Every release is git-tagged.

---

## MCP Server — CODEC Inside Claude, Cursor, VS Code

CODEC exposes tools as an MCP server. Any MCP-compatible client can invoke CODEC skills directly:

```json
{
  "mcpServers": {
    "codec": {
      "command": "python3",
      "args": ["/path/to/codec-repo/codec_mcp.py"]
    }
  }
}
```

Then in Claude Desktop: *"Use CODEC to check my calendar for tomorrow."*

Skills opt-in to MCP exposure with `SKILL_MCP_EXPOSE = True`. Input validation enforces 5KB task / 10KB context limits with type checking on every call.

### Configuring which skills CODEC exposes over MCP

CODEC defaults to **opt-in**: a skill reaches the MCP surface only if it opts in itself (`SKILL_MCP_EXPOSE = True`) or you list it. Three keys in `~/.codec/config.json` control the policy:

| Option | Default | Effect |
|---|---|---|
| `mcp_default_allow` | `false` | When `false` (recommended), a skill is exposed only if it sets `SKILL_MCP_EXPOSE = True` or is listed in `mcp_allowed_tools`. When `true`, every skill is exposed unless it sets `SKILL_MCP_EXPOSE = False`. |
| `mcp_allowed_tools` | `[]` | Extra skills to expose while `mcp_default_allow` is `false`, for skills that do not set `SKILL_MCP_EXPOSE = True` themselves. Example: `["calculator", "weather", "memory_search"]`. |
| `mcp_blocked_tools` | `["terminal", "process_manager", "pm2_control"]` | Never exposed. Over stdio this list replaces the default (`mcp_blocked_tools_stdio` wins if set). Over HTTP it is added to a built-in list that config cannot shrink: `python_exec`, `terminal`, `process_manager`, `pm2_control`, `ax_control`, `standing_rules`, `create_skill`. |

Over HTTP, tools with side effects wait for the owner to tap **Allow** in the PWA on every call: `delegate`, `scheduler`, `mouse_control`, `clipboard`, `screenshot_text`, and every `chrome_*` tool except `chrome_scroll`.

Long jobs are off by default. With `"claude_jobs": {"enabled": true}` the client also gets one tool, `codec_job`, to ask for a crew, an image, a Vibe build or a Project. Each one waits for the owner's **Allow** (a Project: for the approval of its plan). Restart the dashboard and the MCP server after a change.

Example config snippet:

```jsonc
{
  "mcp_default_allow": false,
  "mcp_allowed_tools": ["calculator", "weather", "memory_search", "google_calendar"],
  "mcp_blocked_tools": ["terminal", "process_manager", "pm2_control"]
}
```

Restart `codec-mcp-http` (HTTP transport) or the host MCP client (stdio transport) after changes.

### What this unlocks (that Claude alone can't do)

Claude Desktop/Code/Cursor gain — through this one MCP bridge — everything CODEC already owns on *your* machine:

- **Your Mac, your apps** — native macOS control: mouse/keyboard via vision model, screenshot text extraction, app switching, clipboard, brightness/volume, Philips Hue, Spotify, Apple Notes, Reminders, Clock timers, music. No browser sandbox.
- **Your memory** — FTS5-searchable history of every CODEC conversation. Claude can recall what *you* said weeks ago, not just this chat.
- **Your skills, not Anthropic's** — 94 pluggable CODEC skills instantly callable as tools. Write one locally in Python, it shows up in Claude without a deploy.
- **Your LLM, your choice** — same skill catalog works whether the brain is local Qwen (offline, private) or cloud Claude. The toolkit outlives the model.
- **Your voice pipeline** — Whisper STT, Kokoro TTS, wake-word — all reachable from the chat loop if you want voice output of a Claude answer.

One install. Claude stops being a chat window and becomes a driver for the machine it's running on.

### Bidirectional MCP — agent-to-agent on the open protocol

CODEC is **both an MCP client and an MCP server.** As a *client* it consumes tools from any MCP host; as an MCP server it exposes its 94 skills, searchable memory, and voice pipeline to any MCP client — Claude, Cursor, VS&nbsp;Code, or **another CODEC.** Point two Macs at each other and they peer directly: **agent-to-agent** collaboration over the same protocol Anthropic standardized — no middleman cloud, each side keeping its own data local.

---

## Debugging & Development

**Recommended tools:**

| Tool | How it helps |
|---|---|
| **[Claude Code](https://claude.ai/claude-code)** | Terminal AI — reads the full codebase, runs commands, fixes errors in context |
| **[Cursor](https://cursor.com)** | AI IDE — navigate CODEC's 230+ files, refactor, debug with full project awareness |
| **[Windsurf](https://windsurf.ai)** | AI IDE — strong at multi-file reasoning |
| **[Antigravity](https://antigravity.dev)** | AI debugging assistant — paste errors, get fixes with codebase context |

**Quick debug commands:**

```bash
# Check all services
pm2 list

# Check specific service logs
pm2 logs open-codec --lines 30 --nostream        # Main CODEC process
pm2 logs codec-dashboard --lines 30 --nostream    # Dashboard API
pm2 logs codec-dictate --lines 10 --nostream      # Dictation hotkeys
pm2 logs codec-watchdog --lines 10 --nostream     # Process watchdog
pm2 logs whisper-stt --lines 10 --nostream        # Speech-to-text
pm2 logs kokoro-82m --lines 10 --nostream         # Text-to-speech
pm2 logs codec-imessage --lines 10 --nostream     # iMessage agent
pm2 logs codec-telegram --lines 10 --nostream     # Telegram bot

# Verify LLM is responding
curl -s http://localhost:8083/v1/models | python3 -m json.tool

# Verify dashboard is up
curl -s http://localhost:8090/health

# Restart everything
pm2 restart all

# Full health check
python3 -c "from codec_config import *; print('Config OK')"
```

**Common issues:**

<details>
<summary><strong>Keys don't work</strong></summary>

- macOS stealing F-keys? System Settings → Keyboard → "Use F1, F2, etc. as standard function keys"
- After config change: `pm2 restart open-codec`
</details>

<details>
<summary><strong>Wake word doesn't trigger</strong></summary>

- **Check logs first**: `pm2 logs open-codec --lines 30 --nostream | grep -i wake`
- **Energy too low?** Look for `Wake mic: energy=XX (threshold=YY)`. If energy < threshold, speak louder or lower `wake_energy` in `~/.codec/config.json` (default: 130)
- **Whisper mishearing?** Look for `Wake heard: 'xxx'` — Whisper often transcribes "Hey CODEC" as "and codec", "and kodak", "hey codex". All common variants are matched automatically via keyword detection (any text containing "codec", "codex", "kodak", etc. triggers)
- **Whisper hallucinating?** Long repetitive transcriptions (100+ chars of gibberish) are filtered automatically
- **Mic not found?** Listener defaults to "default" CoreAudio device, but prefers Anker webcam mic if found. Check: `python3 -c "import sounddevice as sd; [print(f'{i}: {d[\"name\"]}') for i,d in enumerate(sd.query_devices()) if d['max_input_channels']>0]"`
- **Mic permission?** Python must be in System Settings → Privacy → Microphone. Run `python3 request_mic.py` in iTerm to request access
- **sox not found?** PM2 doesn't inherit shell PATH. CODEC auto-adds `/opt/homebrew/bin` to PATH and resolves sox via `shutil.which()`
- **state["active"] blocking?** Wake word runs independently of F13 toggle — no need to press F13 first. Wake word auto-activates CODEC when triggered
- **Bluetooth headphones?** A2DP mode records silence from CLI. Use wired mic or webcam mic
</details>

<details>
<summary><strong>No voice output / Voice call issues</strong></summary>

- Check Kokoro TTS: `curl http://localhost:8085/v1/models`
- Fallback: `"tts_engine": "say"` in config.json (macOS built-in)
- Disable: `"tts_engine": "none"`
- **Voice toggle:** Check the burger menu on any page — Voice Replies ON/OFF persists via localStorage across all pages
- **Double TTS playback?** A dedup guard prevents the same text playing twice. If you hear duplicates, restart: `pm2 restart codec-dashboard`
- **Qwen 3.6 reasoning/content split**: MLX server puts thinking in `reasoning` field, actual answer in `content`. With low `max_tokens`, model burns all tokens on thinking → empty `content`. Fix: set `max_tokens: 2000+` and only read `content` field, filter `<think>` tags
- **Voice screenshot silent after "analyzing"**: If mic noise sets `self.interrupted` flag during long operations (screenshot/vision), it kills subsequent responses. Fix: clear `self.interrupted` before speaking response
- **RGBA→JPEG crash**: macOS screenshots are PNG with alpha (RGBA). Must `img.convert("RGB")` before saving as JPEG
</details>

<details>
<summary><strong>PM2 says "Script not found: /usr/local/bin/python3.13"</strong></summary>

- Five services (codec-mcp-http, codec-dictate, codec-autopilot, codec-observer, codec-agent-runner) run on Python 3.13. `ecosystem.config.js` looks for `python3.13` in `/usr/local/bin`, then `/opt/homebrew/bin`, then your `PATH`, and falls back to `python3`.
- Install it if it is missing: `brew install python@3.13` (or the python.org installer), then `pm2 start ecosystem.config.js` again.
- Python 3.13 somewhere else? Point CODEC at it: `CODEC_PYTHON=/path/to/python3.13 pm2 start ecosystem.config.js`.
</details>

<details>
<summary><strong>Dictate not working</strong></summary>

- **Check logs:** `pm2 logs codec-dictate --lines 20 --nostream`
- **Cmd+R not recording?** Ensure codec-dictate is running: `pm2 status codec-dictate`. If errored, restart: `pm2 restart codec-dictate`
- **Text not pasting?** CODEC uses `pyautogui.hotkey('command', 'v')` for reliable cross-app paste. If using osascript keystroke, it can drop the Cmd modifier — this was fixed in v2.0
- **Hands-free live typing (F5) not working?** Tap F5 (no modifier) to toggle. A red `LIVE · press F5 to stop` pill appears top-center. If F5 also triggers macOS Dictation, disable it: System Settings → Keyboard → Dictation → turn off the shortcut. Check that pyperclip and pyautogui are installed: `pip3 install pyperclip pyautogui`
- **Overlay not showing?** Requires tkinter. On Python 3.13: `brew install python-tk@3.13`. The overlay is a separate subprocess — if it crashes, dictation still works (just no visual feedback)
- **Sox "no default input device"?** Check: `sox -d -r 16000 -c 1 -t wav test.wav trim 0 2` — if this fails, set your mic in System Settings → Sound → Input
</details>

<details>
<summary><strong>Draft/paste not working (IC-1)</strong></summary>

- **Path mismatch**: `DRAFT_TASK_FILE` in codec.py must match `TASK_FILE` in codec_watcher.py. Both should be `~/.codec/draft_task.json`
- Run smoke test: `python3 tests/test_smoke.py` — checks path alignment automatically
- Check watcher: `pm2 logs codec-dashboard --lines 10 --nostream | grep -i draft`
</details>

<details>
<summary><strong>Screenshot crashes (IC-3)</strong></summary>

- **NameError: `log` not defined**: codec.py uses `print()` not `log.info()`. If you see `log.xxx()` calls, replace with `print(f"[CODEC] ...")`
- Run smoke test: `python3 tests/test_smoke.py` — checks for undefined references
</details>

<details>
<summary><strong>Dashboard not loading</strong></summary>

- Check: `curl http://localhost:8090/health`
- Restart: `pm2 restart codec-dashboard`
- Remote via Cloudflare: `pm2 logs cloudflared --lines 3 --nostream`
- Remote via Tailscale: access CODEC at `http://100.x.x.x:8090`
</details>

<details>
<summary><strong>Agents timing out</strong></summary>

- First run takes 2-5 min — multi-step research with multiple searches
- Check: `pm2 logs codec-dashboard --lines 30 --nostream | grep -i agent`
- Agents run as background jobs — no Cloudflare timeout
</details>

<details>
<summary><strong>Flash Chat empty or not loading</strong></summary>

- **Empty chat?** Check auth — if not authenticated, the API returns `{"error":"Not authenticated"}` instead of an array, which silently fails. Log in first.
- **Messages in wrong order?** Flash Chat shows newest at bottom (reversed). If you see newest on top, restart: `pm2 restart codec-dashboard`
- **F13/F16 commands showing in Flash Chat?** Session cleanup was writing to the conversations table. This was fixed — session commands should only appear in History and Audit tabs.
</details>

<details>
<summary><strong>Microphone sending messages automatically</strong></summary>

- The mic button in the dashboard and chat uses continuous mode with `interimResults: true`. It does NOT auto-send — you must click the send button.
- If messages are auto-sending, clear browser cache and reload. An older cached version may have the auto-send behavior.
- The mic shows a red square stop button while recording. Click it to stop, then send manually.
</details>

<details>
<summary><strong>tkinter errors in Terminal sessions</strong></summary>

- Agent sessions spawn in Terminal via `python3.13`. If python3.13 doesn't have tkinter, command preview dialogs fail with `ModuleNotFoundError: No module named '_tkinter'`.
- Fix: `brew install python-tk@3.13`
- CODEC wraps all tkinter imports in try/except — if tkinter is missing, safe commands auto-approve and dangerous commands auto-deny.
</details>

<details>
<summary><strong>Stuck processes eating RAM</strong></summary>

- CODEC includes a watchdog (`codec-watchdog` in PM2) that monitors CODEC's own processes only (`codec_*.py` scripts, scripts in the CODEC repo, CODEC's MLX servers). Your other Python, Terminal and iTerm processes are never touched.
- It flags processes using >500MB RAM with <0.5% CPU for 10+ consecutive minutes (truly stuck/zombie). By default it only reports them (dashboard notification + audit log); it kills them only when `"watchdog": {"enforce": true}` is set in `~/.codec/config.json`.
- Active processes are never killed — a model using 8GB at 80% CPU is safe.
- Check status: `pm2 logs codec-watchdog --lines 20 --nostream`
- If the watchdog itself is not running: `pm2 restart codec-watchdog`
</details>

<details>
<summary><strong>Complex questions not opening Terminal</strong></summary>

- CODEC routes queries by complexity: short queries (<60 chars AND <8 words) try instant skills first. Longer or complex questions always open a Terminal agent session.
- If a complex question is handled by a skill instead of Terminal, it's because a skill trigger matched. Check: `pm2 logs open-codec --lines 20 --nostream | grep -i skill`
- To force Terminal: make sure the question is >60 chars or >8 words, or doesn't match any skill trigger.
</details>

---

## Project Structure

```
codec.py              — Entry point (hotkeys, dispatch, wake word, recording)
codec_identity.py     — Shared CODEC identity, voice prompt, chat prompt
codec_config.py       — Configuration + transcript cleaning + 46 dangerous patterns
codec_dictate.py      — Dictation hotkeys (Cmd+R hold-to-speak, F5 hands-free live typing)
codec_watchdog.py     — Process monitor (kills stuck/zombie processes)
codec_dispatch.py     — Skill matching and dispatch (with fallback)
codec_agent.py        — LLM session builder
codec_agents.py       — Multi-agent crew framework (12 crews, 7 tools)
codec_agent_plan.py   — Project planner (Qwen draft + permission manifest, Step 8)
codec_agent_runner.py — Project execution daemon (PM2, Step 9 — Phase 3 substrate)
codec_agent_messaging.py — Project reply queue (approval/abort/answer plumbing)
codec_voice.py        — WebSocket voice pipeline (reconnect, heartbeat)
codec_voice.html      — Voice call UI
codec_dashboard.py    — Web API + dashboard (135+ endpoints across routes/)
codec_dashboard.html  — Dashboard UI (Flash Chat, History, Audit, Settings, Stats, Skills)
codec_chat.html       — Chat UI (agents, file upload, voice input)
codec_vibe.html       — Vibe Code IDE (Monaco editor + live preview)
codec_cortex.html     — Cortex system overview (neural map, product grid)
codec_audit.py        — Audit logger (JSON-line, HMAC-signed, daily rotation, 30 days kept, thread-safe)
codec_auth.html       — Authentication (Touch ID + PIN + TOTP 2FA)
codec_textassist.py   — 8 right-click services
codec_search.py       — DuckDuckGo + Serper search
codec_imessage.py     — iMessage agent (trigger-based, vision, voice, smart agents)
codec_telegram.py     — Telegram bot (DM support, conversation memory, markdown)
codec_mcp.py          — MCP server (input validation, opt-in exposure)
codec_memory.py       — FTS5 memory search (WAL, BM25, injection prevention)
codec_compaction.py   — Context compaction (LLM-based summarization)
codec_heartbeat.py    — Health monitoring (5 services) + daily DB backup
codec_session.py      — Agent session runner (resource limits, command preview)
codec_scheduler.py    — Cron-like agent scheduling
codec_marketplace.py  — Skill marketplace CLI
codec_overlays.py     — AppKit overlay notifications (fullscreen compatible)
ax_bridge/            — Swift AX accessibility bridge
swift-overlay/        — Native macOS status bar app (NSPanel, event JSONL poller)
skills/               — 94 built-in skills (incl. vision mouse control)
tests/                — 1,386 test functions across 99 files (1,685 collected via pytest --collect-only)
request_mic.py        — macOS microphone permission helper (AVFoundation)
install.sh            — One-line installer
install.ps1           — The installer for Windows 11 (preview)
setup_codec.py        — Setup wizard (9 steps)
ecosystem.config.js   — PM2 process management (16 services)
```

**CODEC Pilot** is parked (v3.5) and no longer part of the product. Its skill, route proxy, vendored copy, and PM2 entry were unhooked from this repo in v3.5; the engine itself lives on in the separate `AVADSA25/codec-pilot` repo (see [docs/PILOT-PARKED.md](docs/PILOT-PARKED.md)).

---

## Updating CODEC

CODEC has two update paths, both under your control:

**1. In-app auto-update (Sparkle-compatible, since v3.2)** — the dashboard polls a signed appcast every 6h and shows a banner when a newer version is available. Every download is verified against an embedded Ed25519 public key before installing, so a tampered build is refused.

**2. Manual / development:** `git pull` the source checkout and restart PM2 — preferred when you're developing against the codebase.

```bash
cd ~/codec-repo
git pull origin main
pm2 restart all
```

The auto-update feed lives at `releases/latest/download/appcast.xml` in the dedicated [`AVADSA25/codec-updates`](https://github.com/AVADSA25/codec-updates) repo. The host is a one-line config switch (`sparkle_feed_url` / `CODEC_APPCAST_PREFIX`) for moving to a custom domain or Cloudflare R2 later.

**If you customized `config.json`** — your config lives in `~/.codec/config.json`, not in the repo. Updates never overwrite it.

**If you added custom skills** — skills in `skills/` are safe. `git pull` only updates core files. If there's a merge conflict on a skill you modified, Git will tell you.

**After major version bumps** (e.g. v2.0 → v2.1), check the [CHANGELOG](CHANGELOG.md) for new config options or dependencies:

```bash
# Check if new Python packages are needed
pip3 install -r requirements.txt

# Re-run setup wizard if new features need configuration
python3 setup_codec.py
```

---

## What's Coming

> **Project mode** (drop-a-project autonomy) is live and ships as part of **CODEC Overview**.
>
> **CODEC Pilot** (browser automation) is **parked as of v3.5.** Google blocks account sign-in from any CDP-controlled browser, and cookie walls plus bot challenges make a large share of real sites unusable — it needs a considerably deeper build before it can be trusted as a product. The engine is preserved in the separate `AVADSA25/codec-pilot` repo (see [docs/PILOT-PARKED.md](docs/PILOT-PARKED.md)) rather than deleted.

**Phase 3.5 (in progress)** — UX + polish on top of the autonomous-agent substrate:

- [ ] **Anchor example end-to-end run** — drop the Marbella property bot project, document the run from plan-draft to final notification (`docs/PHASE35-ANCHOR-EXAMPLE-RUN.md`)
- [ ] **Proactive intelligence overlay** — observer-driven contextual nudges via Step 6 trigger system (*"You've been on this Notion doc 30 min, want a summary?"*) with strict not-invasive defaults (1 suggestion / hour max, easy dismiss, per-pattern kill switch)
- [ ] **Dedicated `blocked_on_qwen` status** — daemon-driven auto-resume when Qwen recovers (cleaner UX than reusing `blocked_on_permission` for LLM outages — Step 9 review C2)
- [ ] **Read-paths runtime enforcement** — `Action.reads_path` field + LLM prompt update to symmetric read/write gating (Step 9 review M4)
- [ ] **Multi-channel notifications** — at agent-spawn time, optionally route updates to macOS banner / iMessage / Telegram alongside PWA

**Beyond Phase 3:**

- [ ] iMessage voice notes (TTS briefing delivered as audio attachment)
- [ ] WhatsApp integration (third messaging channel)
- [ ] Linux support
- [ ] Windows: voice, hotkeys, dictation, browser control, screenshots and running code (a first version is there, see [Windows (preview)](#windows-preview))
- [ ] Multi-machine sync (skills + memory across devices)
- [ ] iOS app (dictation + remote dashboard)
- [ ] Streaming voice responses (first token plays while rest generates)
- [ ] Multi-LLM routing (fast model for simple, strong model for complex)

---

## Contributing

All skill contributions welcome. 94 built-in skills, 1,300+ tests, marketplace growing.

```bash
git clone https://github.com/AVADSA25/codec.git
cd codec && ./install.sh
python3 -m pytest   # all tests must pass
```

On Windows, install it as in [Windows (preview)](#windows-preview).

See [CONTRIBUTING.md](CONTRIBUTING.md) for the skill template and trigger matching rules.

---

## Acknowledgements

- The iMessage integration reads the native macOS Messages database directly, inspired by [Photon's imessage-kit](https://github.com/photon-hq/imessage-kit) and extended with full LLM, vision, and multi-agent support.

---

## Support the Project

If CODEC saves you time:

- **Star** this repo
- **[Donate via PayPal](https://paypal.me/avadsa25)** — ava.dsa25@proton.me
- **Enterprise setup:** [avadigital.ai](https://avadigital.ai)

**Paid Mac app — $99/year.** A signed, notarized, one-click install with managed setup and an optional cloud-LLM tier, for people who'd rather not assemble the local stack by hand. The open-source build stays **free and MIT, forever** — the paid app is convenience + managed setup + cloud-LLM, never a paywall on the engine. [Details → avadigital.ai/codec](https://avadigital.ai/codec)

---

## Professional Setup

Need CODEC configured for a business, integrated with existing tools, or deployed across a team?

[Contact AVA Digital](https://avadigital.ai) for professional setup and custom skill development.

---

<p align="center">
  Star it. Clone it. Rip it apart. Make it yours.
</p>
<p align="center">
  Built by <a href="https://avadigital.ai">AVA Digital LLC</a> · MIT License
</p>
