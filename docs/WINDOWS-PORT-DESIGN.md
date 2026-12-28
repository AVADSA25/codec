# CODEC on Windows (design)

Status: stages 0 and 1 approved by the owner on 2026-12-24 and built the same day (results in section 7). The later stages
need their own go. Written 2026-12-24, checked on main e5b4f18. Sections 4 to 6 are the plan, corrected where stage 1 was
built differently.

## 1. The short answer

CODEC can run on Windows from the same code, in the same two editions as on the Mac: open source (installed from
GitHub) and licensed (an installer with a key). It is a medium to large job, not a rewrite.

- 232 of the 325 Python modules contain no Mac-only call. 93 contain at least one.
- 105 modules fail to load on Windows today, because of 14 modules that the others import. Portable file locks bring
  that down to 12, and portable process limits to 2. Those 2 are Mac-only programs.
- The hard parts are few: running commands safely, the speech servers, desktop control, and the signed installer.
- Estimated size: about 11,000 lines with tests, in five stages. Stage 0 replaces this estimate with a measured list.

What a Windows user will notice most: the Mac's local model (35B) does not fit a normal laptop. Section 9 says what
that means.

## 2. How this was checked

| Claim | Basis |
|---|---|
| Module, skill and call counts | A script that parsed every module (tests and packaging left out). Nothing was run on Windows. |
| Package list | Resolved for Windows with `uv pip compile`, nothing installed. All 143 packages have ready-made Windows files for Python 3.12, on Intel/AMD and on Arm. `docopt` is the one exception, and the Mac lock already leaves it out. No GPL package in the list. |
| Model, speech and sandbox programs | Their GitHub releases, documentation and open issues, read on 2026-12-24. |
| Windows, signing and Store rules | Microsoft's own pages, read on 2026-12-24. |
| Sizes and stage lengths | Estimates, from the size of the Mac parts and earlier work in this repo. |

Still not checked, because it needs a real laptop: speed there, passkeys on a Windows page, and antivirus alarms. What
stage 0 measured on GitHub's Windows machines is in section 7.

## 3. The shape

**Native Windows, not WSL.** WSL (Linux inside Windows) cannot watch hotkeys, read the active window, paste into other
programs or start with the user's session. Those are what CODEC is for.

**One codebase.** Mac code stays where it is. A Windows branch or a `*_win.py` file sits next to it. No fork.

**Windows 11 on Intel and AMD first.** Windows 10 gets no sandbox (section 6), so it can only ever be a reduced
version: later, if somebody asks. Arm laptops look possible (all packages exist) but come after.

**Two editions, as on the Mac:**

| | Open source | Licensed |
|---|---|---|
| Install | `install.ps1` from GitHub | `CODEC-Setup.exe` |
| Python | 3.12, in its own folder | 3.12, bundled |
| Packages | `requirements.txt` | Hash lock for Windows |
| Chat model | Ollama, own key, or any compatible address | AVA's server, own key, or a local model |
| Key | None | One key, one computer |
| Signed | No | Every program file and the installer |

## 4. What works, what needs work, what stays on the Mac

**Expected to work after stage 0** (from reading the code): chat, memory, facts, search, Notes, schedules, Google (mail,
calendar, documents), crews, Projects, the permission gate, Telegram, the Claude connector, plugins, the audit log,
backups, the pages, the licence check, the update check.

**Needs a Windows part:**

| Area | Mac today | Windows |
|---|---|---|
| File locks (7 modules) | `fcntl` | `msvcrt`, one byte far past the end of the file, so the file stays readable |
| Replacing a file in use | Always works | Fails while another program has it open: retry for up to 2 s |
| Text files (208 `open()` calls without an encoding) | UTF-8 | `PYTHONUTF8=1` for every service |
| Secrets | Keychain | Windows data protection (DPAPI, bound to the user's sign-in) |
| Services | PM2 or launchd | One small supervisor, started at sign-in |
| Process groups and limits (9 modules) | `killpg`, `resource` | Job Objects |
| Path guards, danger check | Mac and Unix rules | A Windows layer (section 6) |
| Desktop calls (34 modules use `osascript`, 13 `afplay`, 12 `open`, 8 `screencapture`) | Mac programs | One helper module, Windows system calls |
| Chat model | mlx-vlm or Splash | llama.cpp's `llama-server` |
| Speech to text | mlx-whisper | whisper.cpp's `whisper-server` |
| Voice | mlx-audio with Kokoro | Kokoro through onnxruntime |
| Text in a screenshot | Vision model | Windows' built-in text recognition |
| PDF text | pdftotext or PDFKit | pypdfium2 |
| App window, overlay | Swift | Edge in app mode, tray icon, the existing tkinter overlay |
| Webcam | AVFoundation | The browser's own camera access |
| Words such as "this Mac", Keychain, Touch ID | About 110 files, many only in comments | A word switch per system |

**Skills:** 94 in total, 59 with no Mac call. After stage 2, 85 are offered on Windows. The other 9 are listed with their
reason in `codec_skill_registry.NOT_ON_WINDOWS`: `python_exec` and `terminal` wait for stage 3; the rest belongs to the
Mac or is off at first (next line).

**Hidden on Windows:** iMessage, Apple Notes, Reminders, Touch ID, Mac Quick Actions, the Remote Control helper, Gate
(`web_sites`). **Off at first:** mouse control by the vision model, control of other programs' buttons, and Create image
(set up for Apple graphics, about 19 GB of graphics memory).

## 5. Design by area

**Locks.** `codec_jsonstore` gets one lock and one unlock function. The six other modules that import `fcntl` directly
use them. On the Mac the call stays `fcntl.flock`.

**Secrets.** `codec_keychain` gets a Windows backend: each value encrypted with `CryptProtectData` for the current user,
kept in one file under the existing lock. Windows' Credential Manager is not used, because an entry holds at most 2,560
bytes and a connector sign-in can be larger. The connector sign-ins (`keyring`) move to the same store. The limit is the
same as on the Mac: a program running as the user can ask for the values. The old headless fallback is never used on
Windows.

**Supervisor.** `codec_supervisor.kind()` gets a third value, `windows`. A per-user process starts the services at
sign-in, restarts them with a growing delay, caps the logs, and ends everything with itself (Job Object). Its service
list is `packaging/windows/services.json`; a test compares it with `ecosystem.config.js`. Other CODEC processes ask it for
a restart, a stop or a start through a small file in `~/.codec` that holds service names only, never a command. A service
is stopped with Ctrl+C, and ended after 5 seconds if it still runs. Status has PM2's shape, so the heartbeat, Connections
and Cortex read it unchanged. Nothing restarts the supervisor itself before the next sign-in or a click on CODEC in the
Start menu.
`restart_for_switch()` gets a Windows branch; the Mac branches do not change. No administrator rights, no Windows
service, no Node.

**Chat model.** Ollama (already the default in `setup_codec.py`), own key, or AVA's server. Since stage 2 also
`llama-server` on the current port, one model, plain processor build (a Vulkan build for graphics chips is not tested
yet). It already has what CODEC uses: tool calls, a thinking limit, sleep when idle, loopback by default. The
one-model rule stays. `codec_cookbook/serve.py` can already start it.

**Speech.** Both servers keep their ports and addresses, so no caller changes. `whisper-server` can answer on
`/v1/audio/transcriptions`; it gets WAV only, so no ffmpeg. The voice server is new and small: the Kokoro ONNX file
(Apache-2.0), onnxruntime (MIT), misaki (Apache-2.0) and the existing `codec_letter_sounds`. The ready-made
`kokoro-onnx` package is out: it needs espeak and phonemizer (GPL). If Kokoro is too slow on a laptop, Windows' own
voice is the fallback.

**Hotkeys and dictation.** pynput stays. The laptop preset already exists (F6 on and off, F8 talk, F9 type, F5 live
dictation). Paste is a sent Ctrl+V. Hotkeys do not work while a program running as administrator is in front; Windows
blocks that on purpose.

**Browser control.** Through the debugging port, in a browser window with its own profile. Since Chrome 136 the port is
ignored for the user's normal profile, so the user signs in once in CODEC's window.

**Folders.** Documents and Desktop are asked from Windows, not built as `~/Documents`: on many PCs OneDrive has moved
them. Files saved there then go to Microsoft's cloud; the README says so.

**Open-source install.** `install.ps1` checks the Windows version, fetches Python 3.12 into CODEC's own folder, installs
the packages, runs the existing setup questions and registers the start at sign-in. It never asks for administrator
rights and never turns a protection off. It refuses a folder that other accounts of the PC can change (`C:\`, a second
drive), because CODEC's own files run with the user's rights. Packages come without a hash check, as in the Mac's open
source install; the hash lock belongs to the licensed edition.

**Licensed install.**
- Python 3.12.16 from python-build-standalone. python.org stopped publishing Windows files for 3.12 at 3.12.10, and the
  voice packages do not support 3.13.
- A Windows hash lock, a Windows model list with pinned versions, and a Windows notices file, all with the Mac's rules.
- Per user, no administrator rights, built with Inno Setup (already on GitHub's machines; commercial users are asked to
  buy a licence).
- First start: key, model choice, microphone test. The key goes to the same licence server, with an id derived from
  Windows' machine id. The key is stored only in the secrets store.
- Updates through `codec_update.py`, with a separate Windows feed and the existing signature check.
- Every `.exe`, `.dll` and `.pyd` is signed, not only the installer. Windows' Smart App Control checks each one: another
  Python desktop app was reported not to start on a PC with it on. Its 85 `.pyd` files and 17 of its `.dll` files were
  unsigned.
- The uninstaller asks before it removes the user's data.

## 6. Security on Windows

These rules come before features. Where a rule cannot be met, the feature is off and the page says why.

1. **No code runs outside a sandbox** where the Mac has one: `python_exec`, the crew shell, Run code and Vibe agent
   commands. There is no unprotected fallback.
2. **The sandbox is Microsoft's MXC** (MIT), process container mode. It needs no administrator rights and Windows 11 with
   the August or September 2026 updates or later. CODEC probes it at start. No sandbox means the four features are off.
3. **It is young** (1.0 in October 2026), and these open problems decide when it can be switched on:
   - Commands with no network can still send data out through Windows' web-folder service (issue 1930). Stage 3 does not
     ship until our own test shows this closed.
   - Deleting files with `del` or `Remove-Item` is refused in allowed folders (1676), and PowerShell script files do not
     start (1607). Python, Node and git can delete.
   - A sandbox whose program starts another one stays in memory until a restart of Windows (1840).
   - By default the machine's own variables go in, secrets included (1818). CODEC passes its own cleaned list.
   - On some PCs it does not start at all (1862).
   - Microsoft's ready-made files send four usage events that cannot be turned off. CODEC builds its own copy without
     them.
4. **The `terminal` skill** has no sandbox on the Mac either, only the danger check and the owner's consent. The Windows
   danger check exists since stage 1 (`codec_wincommands.py`: PowerShell and cmd commands, encoded commands, registry,
   scheduled tasks, disk tools, rights changes, script hosts). It catches slips, it is no boundary, so the skill still
   stays off until stage 3.
5. **Path guards** learn drive letters, backslashes, network paths, device paths, hidden streams (`file.txt:x`), short
   names, reserved names, trailing dots and junctions. Blocked: the Windows and program folders, both Startup folders,
   browser profiles, credential folders, and everything the Mac list blocks. Writes of file types that Windows runs on a
   double click are refused for the AI, `.js` included, so a Project cannot save a script there yet.
6. **Unchanged:** loopback only, host check, login, internal token, consent questions, skill manifest, plugin list, audit
   signatures, the blocked lists for remote callers.
7. Mac tests of a security rule get a Windows twin. They are never just skipped.

## 7. Stages

Each stage is its own set of pull requests. The Mac and Linux checks stay green in every one.

| Stage | Content | Done when | Size (estimate) |
|---|---|---|---|
| **0. Real list** | Locks and `resource` made portable. A Windows job on GitHub. Sandbox probe and first speed figures on that machine. | Every module loads on Windows, the whole test suite runs, and each failure has a cause. | 500 lines |
| **1. Open source, core** | Secrets, supervisor, text encoding, paths and danger check, helper module, `install.ps1`, page wording, Mac-only skills hidden. Model through Ollama, own key or AVA. | Clean Windows 11: install, chat, memory, Notes, a schedule and a Project work, and survive a restart. A killed service comes back. | 3,500 lines |
| **2. Desktop and voice** | Hotkeys, dictation, wake word, voice call, both speech servers, `llama-server`, screenshots, tray icon, browser control. | Hold the key, speak, and the text lands in Notepad. "Hey CODEC" answers. A voice call works. | 3,000 lines |
| **3. Running code** | Own MXC build, the four code features, the `terminal` skill. | Commands cannot read the user's folders, reach the network or outlive their limit. If one test fails, the stage does not ship. | 1,500 lines |
| **4. Licensed edition** | Bundled Python, lock, installer, key, update feed, signing, uninstaller, notices. | Clean PC with no Python: install, key, first answer, update, uninstall. A second PC is refused. | 2,500 lines |
| **5. Real laptop** | Both editions on a Windows 11 laptop, in a separate Windows account. | The test list passes, and what was found is fixed. | Unknown |

**Stage 0, measured on 2026-12-24** (GitHub's `windows-2025` and `windows-11-arm`):

- **Loading:** 318 of 325 Python files load. Two of the other seven are Mac programs, four act as soon as they are
  imported, and one fails alone on the Mac too (circular import). None is a Windows defect.
- **Tests:** the first full run gave 6,448 passed, 563 failed, 5 errors. About half of the failures had one cause: the
  Vibe agent's safe file open used a flag that Windows does not have. The run before stage 1's features gave 6,894
  passed, 292 failed, 5 errors.
- **Causes of the rest:** file modes such as 0600, which Windows does not have (the tests get a check of the real access
  rights instead); features that are off on Windows by design; `bash` and Mac programs; backslashes in paths; line ends;
  and 12 failures of the plan's path guard, which is stage 1 work.
- **Files in use:** with three programs reading one file without a pause, a plain replace was refused 5,884 times and
  worked 218 times. With the 2 second retry, one writer never failed.
- **Sandbox:** it does not start on `windows-2025`. It works on `windows-11-arm`, a desktop Windows 11: writes only in
  the allowed folder, a blocked file cannot be read, no internet, no loopback. Stage 3's escape tests can run there.
- **Speed:** on 4 threads of a server processor, Qwen3 4B reads 51 tokens a second and writes 14; Granite 3B reads 59 and
  writes 17. A CODEC prompt of 4,000 tokens then takes about 80 seconds before the first word.

**Stage 1, measured on 2026-12-24** (the same two machines, as a normal user with an accent and a space in the name):

- **Tests:** 7,697 passed, 534 skipped, 0 failed on `windows-2025`.
- **Install and use:** all steps pass on both machines. Unpack, `install.ps1`, connect a model, chat, save a fact and a
  note, run a schedule on time, let a Project write a file. A Project goes on after its service was ended. All services
  come back after a stop and a start like a sign-in. The model key is in no file, and no other account can open CODEC's
  files.
- **Updates:** an update from git keeps everything. An update whose packages cannot be installed puts the old program
  files back and starts CODEC again.
- **Found by it and fixed:** a service that had found no model key at its start did not look again for five minutes, so
  Projects failed after the key was entered. The planner kept the model address from before setup.
- **Not covered:** a real laptop, Smart App Control switched on, a virus scanner, Controlled folder access.

**Stage 2, as built** (2026-12-25):

- **Speech to text:** `scripts/win_stt_server.py` on 8084 in front of `whisper-server` (whisper.cpp, base model). It
  changes other sound files to WAV itself, so no ffmpeg.
- **Voice:** `scripts/win_tts_server.py` on 8085, Kokoro through onnxruntime. When it does not answer, Windows' own voice
  speaks. No espeak anywhere.
- **Downloads:** programs and models come from fixed addresses with a fixed size and SHA-256 (`packaging/windows/*.json`).
  A file that differs is deleted, never used.
- **Keys:** F6 on and off, F8 hold to talk, F9 type, F7 dictation. The wake word is off until it is switched on.
- **Browser control:** CODEC opens its own browser window (Chrome or Edge, own profile). It never reads the user's normal
  window, so a site needs one sign-in there.
- **Local model, optional:** `llama-server` with Qwen3-VL 4B on 127.0.0.1:8083, plain processor build, about 3 GB, only
  offered from 16 GB of memory. It reads pictures too, leaves the memory after 15 quiet minutes, and has no web page and no
  tools. The chat prompt is held to 4,000 tokens there. A cut download goes on where it stopped. The setup page says that
  it is slow.
- **Not in it:** mouse control by a vision model, the webcam, Create image, the Cookbook, control of other programs'
  buttons, starting a terminal session (the answer is spoken instead).
- **Needs from Microsoft:** the Visual C++ files. Most PCs have them; without them CODEC says so and shows the link.
- **Still only a laptop can show:** microphone, speakers, the keys held by a hand, "Hey CODEC" in a room, a voice call.

Stages 0 to 2 give the open-source edition. Stage 4 needs 0 to 2, not 3: a licensed version can ship with the
code-running features off. Signing is needed to sell. For a test it is needed only on a PC with Smart App Control on,
where unsigned files may be blocked.

## 8. Tests

- **GitHub's Windows machines** (free for public repositories) run `.github/workflows/windows.yml`: the whole suite on
  `windows-2025`, and "Install and use" on `windows-2025` and `windows-11-arm`. Not required checks until the owner says
  so.
- **"Install and use"** does what a person does, as a normal user with a space and an accent in the name: unpack the ZIP,
  `install.ps1`, connect a model, chat, save a fact and a note, wait for a schedule, let a Project write a file, end
  services and see them come back, sign in again, install once more. The model is a strict stand-in at an address that is
  not this computer, plus one chat with a real Qwen3 0.6B.
- **Tests of the Mac's suite** that cannot run on Windows name their reason, and for a security rule the Windows test that
  takes their place (`tests/platform_twins.py`).
- **Still to come:** sandbox escapes (stage 3) and the licensed installer on a clean machine (stage 4).
- **The laptop:** what no machine at GitHub can show. Microphone, speakers, hotkeys, screen, sleep and wake, antivirus.

## 9. What Windows users must know

- **Local model.** Without a graphics card even a 4B model is slow: over a minute before the first word of a full CODEC
  prompt (section 7), and a Project gives up on a step after 60 seconds without an answer. Suggested: under 16 GB of
  memory, no local chat model; 16 GB, a 3B to 4B model for short questions; a graphics card with 24 GB or a PC with
  64 GB, the Mac's 35B model. Good answers on a normal laptop need AVA's server or an own key, and then text leaves the
  computer. The setup page must say this plainly.
- **Warnings.** A new signed installer still shows a Windows warning until enough people have installed it. An unsigned
  one always does.
- **Smart App Control.** Where it is on, the open-source edition may not start, because its packages are unsigned.

## 10. Rollback

- Each pull request can be reverted alone. Windows code runs only on Windows.
- Not changed: the Mac lock, the Mac app, ports, the audit record format, `memory.db`, and the live services on the
  Studio. No service needs a restart for stage 0.
- The licensed Windows edition has its own feed and file name, so it cannot reach a Mac.

## 11. What could change this plan

| If | Then |
|---|---|
| Stage 0 finds far more failures than expected | Stop, give the new size, ask again |
| The sandbox problems stay open | Stage 3 waits, the rest ships without it |
| A laptop is too slow for Whisper or Kokoro | Smaller Whisper model, Windows' own voice |
| The test laptop has Smart App Control on | Signing moves before stage 5, or the test uses another PC. CODEC never asks a user to turn a protection off |
| Signing is slow or refused | Microsoft Store as a second way: no fee to register, Microsoft signs, but its rules on keys sold outside the Store are unclear |

## 12. Decisions for the owner

1. **Go for stages 0 and 1**, on a public branch with a Windows job. Given on 2026-12-24.
2. **Windows 11 only** for now.
3. **When to start signing.** Recommended: after the laptop test. The service costs about 10 US dollars a month and the
   identity check takes 1 to 30 business days.

## 13. Sources

- MXC: [repository](https://github.com/microsoft/mxc), issues
  [1676](https://github.com/microsoft/mxc/issues/1676), [1607](https://github.com/microsoft/mxc/issues/1607),
  [1818](https://github.com/microsoft/mxc/issues/1818), [1840](https://github.com/microsoft/mxc/issues/1840),
  [1862](https://github.com/microsoft/mxc/issues/1862), [1930](https://github.com/microsoft/mxc/issues/1930)
- [llama.cpp](https://github.com/ggml-org/llama.cpp), [whisper.cpp](https://github.com/ggml-org/whisper.cpp),
  [onnxruntime](https://github.com/microsoft/onnxruntime)
- [Python 3.12 release schedule](https://peps.python.org/pep-0693/),
  [python-build-standalone](https://github.com/astral-sh/python-build-standalone)
- [Unsigned files and Smart App Control](https://github.com/kirodotdev/KiroCrew/issues/46286)
- [Chrome 136 and the debugging port](https://developer.chrome.com/blog/remote-debugging-port)
- [Microsoft Store policies](https://learn.microsoft.com/en-us/windows/apps/publish/store-policies),
  [developer account](https://learn.microsoft.com/en-us/windows/apps/publish/partner-center/open-a-developer-account)
- [Inno Setup licence](https://jrsoftware.org/isorder.php)
- [GitHub's Windows machine](https://github.com/actions/runner-images/blob/main/images/windows/Windows2025-Readme.md)
