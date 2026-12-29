# CODEC Live Demo — SEALED FINAL (22 beats)

> The locked recording scenario. 15 (Apr) → 22 → 25 → 24 → 23 → **22** (webcam, Compare, Pilot cut). Sealed
> and renumbered in **performance order** (run top to bottom). Each beat: exact
> **TRY** line + **EXPECT** + status. The "hidden moats" that aren't separate
> beats live in **§ Name-drop moats** — say them *during* the beat noted.
>
> Status: ✅ verified · ⚠️ needs a decision/check before filming ·
> 🔑 needs Google auth · 🧑 you run (voice/hardware).
>
> **Last sealed:** 2026-07-28.

## Act 1 — It hears you, acts, and types for you

| # | Feature | TRY (live) | EXPECT | Status |
|---|---|---|---|---|
| 1 | Wake word → Calendar + Task | "Hey CODEC — add 'edit and upload demo video' to my calendar tomorrow 3pm, and to my to-do list." | Google Calendar event tmrw 15:00 + a Google Task. *(Re-open Calendar+Tasks later = the "trust receipt".)* | 🧑🔑 |
| 2 | Voice app control | "Open Time Magazine in Safari." | Safari opens time.com | 🧑 |
| 3 | **F5 Live Cursor Typing** | Click into any text field / search bar → hold **F5** → talk normally | Your words stream in live, in place — a free local SuperWhisper (CODEC Dictate) | 🧑 |
| 4 | Instant Read Aloud (Kokoro) | Select a paragraph → Read Aloud | CODEC reads the selection in a natural voice | 🧑 |
| 5 | Vision → draft email reply | Open a client email in Gmail → "Look at my screen and draft a reply." | A polished, context-aware draft appears | 🧑🔑 |
| 6 | Instant Translate (UA→EN) | Select a Ukrainian message → Translate | Instant English in place | 🧑 |

## Act 2 — It sees and controls the machine (pure vision)

| # | Feature | TRY (live) | EXPECT | Status |
|---|---|---|---|---|
| 7 | **Vision Mouse Control (UI-TARS)** — showstopper | On Cloudflare DNS: "Click the DNS button." | Cursor moves to the button and clicks — pixel coords, no accessibility API | ✅ |
| 8 | Think mode + reveal reasoning | Think on → "If 5 machines take 5 minutes to make 5 widgets, how long would 100 machines take to make 100 widgets?" → "Reveal train of thought" | Answers **"5 minutes"** (not 100) + a readable reasoning panel | ✅ |

## Act 3 — Autonomous agents (work while you watch)

| # | Feature | TRY (live) | EXPECT | Status |
|---|---|---|---|---|
| 9 | Deep Research crew | Agent mode: "Research the top 5 Notion competitors and summarize." | Crew launches, streams progress for a few minutes | ✅ |
| 10 | **Project mode** | Project: "Research Notion, Figma and Linear; draft a personalized Head-of-Growth outreach email to each; save as Gmail drafts." Approve the plan once. | Approve once → runs autonomously → 3 Gmail drafts appear | ✅ |
| 11 | Chat auto-escalation | Chat: "plan and build me a 5-page competitor report with charts." | CODEC offers "Start as Project?" + asks the clarifying questions | ✅ |
| 12 | **Vibe** live coding | Vibe: "Build me a snake game." | Code writes itself live in Monaco; preview plays | ✅ |

## Act 4 — The nerve center & oversight

| # | Feature | TRY (live) | EXPECT | Status |
|---|---|---|---|---|
| 13 | Cortex neural map | Open Cortex *(pinned as an OBS corner overlay all demo — see § Recording setup)* | Pulsing zones update live as tools fire | 🧑 |
| 14 | Forensic audit log (16 categories) | Open Audit → filter by category | Skill runs (vision clicks, clipboard reads), consent answers and refusals logged locally, every line HMAC-signed. Say it plainly: it is not a network log (model calls have no line), there is no analytics, and the only requests CODEC makes on its own are the update check and, on the paid app, the licence key (PRIVACY.md) | 🧑 |
| 15 | Deep Research → real **Google Doc** | Open the doc from beat 9 | A real docs.google.com doc: report, citations, native tables | ✅ confirmed working |

## Act 5 — Bidirectional MCP (the differentiator)

| # | Feature | TRY (live) | EXPECT | Status |
|---|---|---|---|---|
| 16 | **CODEC as MCP server** (Claude drives your Mac) | Claude Desktop (CODEC connector on): "Research the 3 best noise-cancelling headphones, then use CODEC to save the summary to my Desktop, add a calendar reminder, and dim my office lights." | Claude thinks; CODEC acts locally: file saved, reminder set, lights dim | ✅ confirmed working (connector set to **Always Allow**) |
| 17 | **Connector tab** (CODEC drives other MCP servers) | Connector tab → toggle Notion on → **Sign in** → say "list tools on notion" | Card flips to **● Signed in** with a **Sign out** option; CODEC lists Notion's tools | ✅ state machine + Keychain-persistent tokens. **Sign in to Notion once before filming.** Toggle **GitHub OFF** — its MCP server publishes no OAuth metadata, so sign-in is impossible without a personal access token |
| 18 | Observer recall | "Hey CODEC, what was I doing 20 minutes ago?" | "Over the last 9 minutes, you were in Claude the whole time. You touched 4 files: …" — conversational, and honest if you ask outside its ~10-min window | ✅ |

## Act 6 — Self-improvement, voice duplex, finale

| # | Feature | TRY (live) | EXPECT | Status |
|---|---|---|---|---|
| 19 | **Self-improve live** | "CODEC, create a new skill that tells me the current moon phase." | CODEC briefs what it'll build and asks "Build it?" → generates → stages it in the **Skills** tab → explains the outcome. Approve it there to activate | ✅ conversational |
| 20 | Voice call + interrupt (RMS duplex) | Start a voice call → interrupt CODEC mid-sentence | It cuts instantly — true duplex, not turn-based | 🧑 worked once — re-confirm on the day |
| 21 | Phone Touch ID remote | On phone at `codec.avadigital.ai` → Touch ID → issue a command | Mac Studio at home executes it | 🧑 |
| 22 | **FINALE** — Hue + Spotify | "CODEC, turn off the lights." then "CODEC, play music on Spotify." | Lights dim, music starts. Cut. | 🧑 |

## § Name-drop moats — say these *during* the beat (the hidden gems, no extra action)

| Moat | Say it during | One-liner |
|---|---|---|
| **Five-pillar moat** | Opening | "Local-first + voice + MCP server *and* client + self-writing skills + zero-dependency runtime — no other project combines all five." |
| Pure-vision (UI-TARS) | 7 | "No accessibility APIs — it screenshots, a vision model finds pixel coords, it clicks like a human eye. Works on any legacy app or Flash frame." |
| 3-agent zero-dep concurrency | 9 | "Up to 3 background agents on a custom sub-800-line thread pool — no LangChain, no CrewAI." |
| Plan-hash tamper + R/W grants | 10 | "The plan is sha256-hashed on approval — if the agent alters its own goals mid-run it auto-aborts. Reads and writes are glob-sandboxed to `~/codec-projects/`." |
| ~~Self-healing replay + HITL takeover~~ (parked with Pilot) | — | "Your click is recorded as an element, not a pixel — so replay survives the page moving. It falls back XPath → CSS → local-LLM rescue; hit a captcha and you take the wheel, then hand back." |
| CCF compression + temporal memory | 13 / 18 | "~65% token reduction; an FTS5 SQLite fact store with valid_from/valid_until — tell it your plans changed and it supersedes the old fact." |
| Watchdog + blocked_on_qwen recovery | 13 / 14 | "A watchdog kills zombie >500MB/<0.5%-CPU processes; if the local model drops mid-project, the agent auto-resumes the moment the port recovers." |
| AppKit overlay over fullscreen | any notification | "A native NSPanel floats status over *any* fullscreen app — watch it appear while I'm full-screen." |
| Proactive nudges → iMessage/Telegram | 18 | "The observer can nudge you — a doc you've dwelled on — to a macOS banner, iMessage, or Telegram. The desktop agent reaches your pocket." |
| Ed25519 signed self-updates | settings | "Updates verify an Ed25519-signed Sparkle appcast against an embedded key — hardened from execution all the way to updates." |

## Cut from the demo
- **Compare across models** (ex-beat 21) — removed 2026-07-21: needs a licensed machine (AVA cloud) to show 3+ columns; on an unlicensed Mac it shows one and makes no comparison.
- **CODEC Pilot** (ex-beat 13) — parked 2026-07-22, unhooked from production in v3.5. Google blocks account sign-in from any CDP-controlled browser, and cookie walls / bot challenges make a large share of real sites unusable. It needs a far deeper build to be trustworthy; the engine is preserved in the separate `codec-pilot` repo (see `docs/PILOT-PARKED.md`), not deleted.
- **Live webcam vision** (ex-beat 8) — removed 2026-07-16. The capture was soft (the Anker C200's lens, not code) and it landed as a gadget rather than a capability. Nothing else depends on it.

## Decide before filming
- **Beat 17** — sign in to Notion once in the Connector tab (it persists now). Toggle **GitHub off** — it can't OAuth (needs a PAT).
- Voice interrupt (now beat 20) — **confirmed working**.

## Pre-record checklist
- Chrome tabs L→R: `avadigital.ai/codec` → GitHub → Gmail → WhatsApp Web → Cloudflare → CODEC Chat
- An empty text field / Notes open for the **F5 live-typing** beat (3)
- Safari: Time Magazine article open
- Claude Desktop: CODEC connector active **and set to Always Allow** (Act 5) — otherwise beat 16 stalls on a per-call approval prompt
- Phone: `codec.avadigital.ai` loaded, Touch ID ready
- Notion signed in (Connector tab, beat 17); Philips Hue reachable; Spotify authorized (finale)
- Vision Mouse tested 10× on the Cloudflare DNS button
- Observer running with a populated buffer
- Cortex window open and **not minimised** — OBS composites it as the corner overlay (persistent visual anchor)
- Fresh Deep-Research + Project chat windows open

## § Recording setup (OBS Studio — free, local, unlimited)

Loom is not usable here: its free tier caps a video at 5 minutes and this run is 15–25.
OBS also keeps the footage **on the machine**, which matters for a local-first product.

**One-time setup**
1. Launch OBS → macOS prompts for **Screen Recording**, **Camera**, **Microphone**. Grant all three, then relaunch OBS (Screen Recording only takes effect after a restart).
2. Settings → Video → Base **3840×2160**, Output (Scaled) **1920×1080**, 30 fps. The UI already renders at a 1080p-equivalent scale, so this is a clean 2:1 downscale and text stays crisp.
3. Settings → Output → Recording: format **MP4**, encoder **Apple VT H264 Hardware**, quality High — the Mac Studio encodes this without stealing CPU from the demo.
4. One scene, four sources, ordered top→bottom:
   - **Display Capture** — the main display
   - **Window Capture** → the **Cortex** window, scaled into a corner (~25% width). This is the persistent visual anchor; there is only one physical display.
   - **Video Capture Device** → *Anker PowerConf C200*, small PiP in the opposite corner
   - **Audio Input Capture** → *Anker PowerConf C200* (your voice) **plus Desktop Audio Capture** (CODEC's TTS, Spotify)
5. **Do not change the system audio input device.** The C200 is the wake-word mic — swapping it risks beat 1.

**Why not the iPhone as webcam:** beat 21 needs the phone in your hand for Touch ID. A Continuity Camera feed would cut out at exactly that beat.

**Before you hit record**
- Focus / Do Not Disturb **on** — kills Slack + iMessage banners. CODEC's own NSPanel overlay is an app-drawn window, so the overlay moat still shows.
- Desktop Audio level-check: play one second of Spotify, confirm the OBS meter moves. If it doesn't, the finale records **silent**.
- Shoot a 30-second throwaway and play it back: face visible, Cortex legible, both audio tracks present.


- Act 1 is the emotional hook — promise (1), deliver, and F5 (3) is an unexpected early "wow".
- Showstopper risk: 7 (Vision Mouse) — if it fails live, skip to 8.
- Core "works while you watch" pair: 10 Project, 12 Vibe.
- Act 5 is THE differentiator: 16 (server) + 17 (client) back-to-back = bidirectional MCP.
- Save Hue + Spotify (22) for the very last frame.
