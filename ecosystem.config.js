/**
 * PM2 Ecosystem Configuration for CODEC
 *
 * Usage:
 *   pm2 start ecosystem.config.js          # Start all services
 *   pm2 start ecosystem.config.js --only codec-dashboard  # Start one service
 *   pm2 stop ecosystem.config.js           # Stop all
 *   pm2 restart ecosystem.config.js        # Restart all
 *
 * Requires: Python 3.10+, mlx-lm, whisper, kokoro installed
 *
 * Every local service binds 127.0.0.1. Remote access goes through the
 * Cloudflare tunnel (which connects to loopback), never a LAN bind.
 *
 * Crash-loop caps (applied to every app by withCrashCaps below). PM2 counts a
 * crash toward max_restarts only if the process died less than min_uptime
 * after starting (default 1s), and only within min_uptime x max_restarts of
 * the last start / `pm2 restart`. With the 1s default, nothing that took more
 * than a second to crash was ever counted — qwen3.6 crash-looped 37 times.
 * min_uptime "60s" counts any death inside the first minute and widens that
 * window (5 x 60s for qwen3.6), so a service that comes up broken after a
 * start, deploy or model switch stops as "errored" instead of looping.
 * A loop that begins long after the last start is still not capped by PM2;
 * exp_backoff_restart_delay slows it down (x1.5 per crash, max 15s, reset
 * after 30s up). The backoff starts at each app's restart_delay, so no app
 * restarts sooner than it did before.
 */
// Python for the services pinned to 3.13: CODEC_PYTHON if set, else the first python3.13
// found in /usr/local/bin (python.org installer), /opt/homebrew/bin (Homebrew on Apple
// Silicon) or on PATH, else plain python3. A hard-coded /usr/local/bin/python3.13 made
// `pm2 start ecosystem.config.js` fail with "Script not found" on Macs where Python lives
// elsewhere (GitHub issue #424).
const fs = require("fs");
const path = require("path");
function findPython313() {
  if (process.env.CODEC_PYTHON) return process.env.CODEC_PYTHON;
  const dirs = ["/usr/local/bin", "/opt/homebrew/bin"].concat((process.env.PATH || "").split(path.delimiter));
  for (const dir of dirs) {
    if (!dir) continue;
    const candidate = path.join(dir, "python3.13");
    try {
      fs.accessSync(candidate, fs.constants.X_OK);
      return candidate;
    } catch (e) { /* not here */ }
  }
  return "python3";
}
const PYTHON313 = findPython313();

function withCrashCaps(app) {
  return {
    min_uptime: "60s",
    exp_backoff_restart_delay: app.restart_delay || 2000,
    ...app,
  };
}

module.exports = {
  apps: [
    // ── Core CODEC (voice + text agent) ──
    {
      name: "codec",
      script: "python3",
      args: "codec.py",
      cwd: __dirname,
      max_memory_restart: "512M",
      restart_delay: 3000,
      max_restarts: 10,
      autorestart: true,
    },

    // ── Dashboard API (FastAPI on :8090) ──
    {
      name: "codec-dashboard",
      script: "python3",
      args: "-m uvicorn codec_dashboard:app --host 127.0.0.1 --port 8090",
      cwd: __dirname,
      max_memory_restart: "256M",
      restart_delay: 2000,
      max_restarts: 15,
      autorestart: true,
    },

    // ── CODEC MCP HTTP bridge (remote Claude access via Cloudflare) ──
    {
      name: "codec-mcp-http",
      script: PYTHON313,
      args: "codec_mcp_http.py",
      cwd: __dirname,
      env: {
        CODEC_MCP_HTTP_HOST: "127.0.0.1",
        CODEC_MCP_HTTP_PORT: "8091",
      },
      max_memory_restart: "512M",
      restart_delay: 3000,
      max_restarts: 10,
      autorestart: true,
    },

    // ── Dictation & hotkey listener (keyboard shortcuts, wake word) ──
    // NOTE: codec-heartbeat and codec-scheduler are unified into codec-dashboard
    {
      name: "codec-dictate",
      script: PYTHON313,
      args: "-u codec_dictate.py",
      cwd: __dirname,
      max_memory_restart: "768M",
      restart_delay: 2000,
      max_restarts: 10,
      autorestart: true,
    },

    // ── MCP Server (tool integration) ──
    {
      name: "codec-mcp",
      script: "python3",
      args: "codec_mcp.py",
      cwd: __dirname,
      max_memory_restart: "128M",
      restart_delay: 3000,
      max_restarts: 10,
      autorestart: true,
    },

    // ── LLM + Vision Server (via mlx_vlm) ──
    // Single unified server on :8083 — the Qwen 3.6 35B model handles both
    // text reasoning and vision, so one mlx_vlm.server replaces the old
    // split mlx_lm(:8081) + VL(:8082) layout. config.json's llm_base_url
    // and vision_base_url both point here.
    //
    // WHICH model it serves comes from ~/.codec/config.json:llm_model, read by
    // the launcher at startup — NOT from this file. That is what lets a model
    // switch restart this process instead of swapping in-place, which is how
    // the server's memory gets reclaimed (see codec_models.restart_server).
    //
    // No max_memory_restart: PM2 measures RSS, and MLX allocates GPU-backed
    // memory that never lands in RSS. This process reads ~60 MB of RSS while
    // holding 20 GB, so the old "8G" guard could never fire — it read as
    // protection that did not exist. `footprint -p <pid>` is the real measure.
    {
      name: "qwen3.6",
      script: "scripts/start_model_server.sh",
      interpreter: "bash",
      cwd: __dirname,
      restart_delay: 10000,
      max_restarts: 5,
      autorestart: true,
    },

    // ── Whisper STT Server ──
    {
      name: "whisper-stt",
      script: "python3",
      args: "whisper_server.py",
      cwd: __dirname,
      max_memory_restart: "1G",
      restart_delay: 5000,
      max_restarts: 5,
      autorestart: true,
    },

    // ── Kokoro TTS Server ──
    // mlx_audio.server, started through our launcher so that it also runs without
    // espeak and ffmpeg (docs/BUYER-SPEECH-SERVER-DESIGN.md).
    {
      name: "kokoro-82m",
      script: "python3",
      args: "scripts/tts_server.py --host 127.0.0.1 --port 8085",
      cwd: __dirname,
      max_memory_restart: "512M",
      restart_delay: 5000,
      max_restarts: 5,
      autorestart: true,
    },

    // ── iMessage Integration (polls Messages DB, replies via CODEC) ──
    {
      name: "codec-imessage",
      script: "bash",
      args: "-c 'python3 codec_imessage.py'",
      cwd: __dirname,
      max_memory_restart: "128M",
      restart_delay: 5000,
      max_restarts: 10,
      autorestart: true,
    },

    // ── Telegram Bot (CODEC via Telegram) ──
    {
      name: "codec-telegram",
      script: "bash",
      args: "-c 'python3 codec_telegram.py'",
      cwd: __dirname,
      max_memory_restart: "128M",
      restart_delay: 5000,
      max_restarts: 10,
      autorestart: true,
    },

    // ── Autopilot (ambient scheduler — fires skills at configured times) ──
    {
      name: "codec-autopilot",
      script: PYTHON313,
      args: "-u codec_autopilot.py",
      cwd: __dirname,
      max_memory_restart: "128M",
      restart_delay: 5000,
      max_restarts: 10,
      autorestart: true,
    },

    // ── Watchdog (kills stuck/zombie processes hogging RAM) ──
    {
      name: "codec-watchdog",
      script: "python3",
      args: "codec_watchdog.py",
      cwd: __dirname,
      max_memory_restart: "64M",
      restart_delay: 5000,
      max_restarts: 10,
      autorestart: true,
    },

    // ── Service watchdog: is the model, speech, voice and MCP bridge port answering? ──
    // Restarts a dead one through PM2 (docs/SERVICE-WATCHDOG-DESIGN.md). Not the RAM
    // guard above. Kill switch: SERVICE_WATCHDOG_ENABLED=false.
    {
      name: "codec-service-watchdog",
      script: PYTHON313,
      args: "-u codec_service_watchdog.py",
      cwd: __dirname,
      max_memory_restart: "128M",
      restart_delay: 5000,
      max_restarts: 10,
      autorestart: true,
    },

    // ── Observer (Phase 2 Step 5 — continuous observation loop) ──
    // Polls active_window + screenshot OCR + clipboard delta + recent
    // files into a 10-min RAM-only ring buffer. Cadence: 60s active /
    // 5min idle (per Q1 + Q4). Kill switch: OBSERVER_ENABLED=false.
    // METADATA-ONLY audit emits — no titles, no OCR text, no clipboard
    // content, no file paths leaked to ~/.codec/audit.log.
    {
      name: "codec-observer",
      script: PYTHON313,
      args: "-u codec_observer.py",
      cwd: __dirname,
      max_memory_restart: "128M",
      restart_delay: 5000,
      max_restarts: 10,
      autorestart: true,
      env: {
        OBSERVER_ENABLED: "true",
      },
    },
    // ── Agent Runner (Phase 3 Step 9 — autonomous plan execution) ──
    // PM2 daemon picks up status=approved plans (from Step 8), executes
    // their checkpoints autonomously via Qwen-3.6 ↔ skill loops with
    // permission gate enforcement. Resume after PM2 restart from last
    // atomic checkpoint (Q5). Multi-agent cap = 3 concurrent (Q6, Q8).
    // Plan-hash tamper detection at run start (Q13).
    // Kill switch: AGENT_RUNNER_ENABLED=false (daemon idles).
    {
      name: "codec-agent-runner",
      script: PYTHON313,
      args: "-u codec_agent_runner.py",
      cwd: __dirname,
      max_memory_restart: "256M",
      restart_delay: 5000,
      max_restarts: 10,
      autorestart: true,
      env: {
        AGENT_RUNNER_ENABLED: "true",
        AGENT_RUNNER_MAX_CONCURRENT: "3",
        PYTHONUNBUFFERED: "1",
      },
    },
  ].map(withCrashCaps),
};
