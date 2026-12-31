#!/bin/bash
# CODEC model server launcher (PM2 process `qwen3.6`).
#
# Reads the ACTIVE model from ~/.codec/config.json instead of hardcoding one, so
# `codec_models.set_active()` can switch models by writing the config and
# restarting this process. A restart is how CODEC reclaims memory: swapping
# models in-place leaks, and repeated in-place switching grew the server to
# 52 GB against a 19 GB model.
#
# Preloads by the SAME identifier the clients send (the hub id, e.g.
# mlx-community/Qwen3.6-35B-A3B-4bit). mlx_vlm caches by exact identifier, so
# preloading a snapshot path while chat requests the hub id makes the first
# request evict the preloaded copy and load the same 19 GB again — the previous
# launcher did exactly that, and it is where the 39 GB footprint peak came from.
#
# uvicorn binds the port only after FastAPI's lifespan finishes, and the preload
# happens in lifespan. So "the port accepts a connection" already means "the
# model is loaded" — that is the readiness signal restart_server() waits on.
#
# The model is pinned (docs/MODEL-MEMORY-GUARD-DESIGN.md, option B): the server
# starts through scripts/mlx_pinned_server.py, which answers 409 to a request
# naming any other model instead of unloading this one and loading (or
# downloading) the other in place. On 17 Nov 2026 eight such swaps took the
# server to 88 GB. config.json "model_pin": false starts mlx_vlm unpinned.
set -euo pipefail

CONFIG="${CODEC_CONFIG:-$HOME/.codec/config.json}"
VENV="${CODEC_MODEL_VENV:-$HOME/codec-qwen38-venv}"
DEFAULT_MODEL="mlx-community/Qwen3.6-35B-A3B-4bit"
DEFAULT_PORT=8083
# Loopback by default: the model server has no auth. Every CODEC client calls
# it on 127.0.0.1/localhost. Set CODEC_MODEL_HOST only if a trusted LAN client
# must reach it.
HOST="${CODEC_MODEL_HOST:-127.0.0.1}"

# Never write .pyc into a signed bundle; it invalidates the code signature.
# Set before the first Python run (the config read below).
export PYTHONDONTWRITEBYTECODE=1

# Interpreter resolution, in order:
#   1. CODEC_MODEL_VENV        — explicit override (dev / CI)
#   2. the app's bundled Python — when this script ships inside the .app at
#      Contents/Resources/app/scripts/, the interpreter with mlx_vlm is at
#      Contents/Resources/python/bin/python3. A buyer's Mac has nothing else.
#   3. ~/codec-qwen38-venv     — the developer machine
#   4. system python3          — last resort, will almost certainly lack mlx_vlm
HERE="$(cd "$(dirname "$0")" && pwd)"
BUNDLED_PY="$HERE/../../python/bin/python3"
PY=""
if [ -n "${CODEC_MODEL_VENV:-}" ] && [ -x "$CODEC_MODEL_VENV/bin/python" ]; then
  PY="$CODEC_MODEL_VENV/bin/python"
elif [ -x "$BUNDLED_PY" ]; then
  PY="$BUNDLED_PY"
elif [ -x "$VENV/bin/python" ]; then
  PY="$VENV/bin/python"
else
  PY="$(command -v python3)"
  echo "start_model_server: no venv and no bundled interpreter — using $PY" >&2
fi

# Model and port both come from config.json so there is ONE source of truth.
# Read with the interpreter chosen above, never a bare python3: on a Mac
# without the Command Line Tools /usr/bin/python3 is only Apple's install stub,
# which fails, and the server would then load DEFAULT_MODEL (the 35B), a model
# a buyer's Mac does not have.
# Any failure here (missing file, bad JSON, no key) falls through to the
# defaults rather than refusing to start — a mute CODEC is the worse outcome.
read -r MODEL PORT PIN ENGINE NEED_MB <<<"$(
  CONFIG="$CONFIG" DEFAULT_MODEL="$DEFAULT_MODEL" DEFAULT_PORT="$DEFAULT_PORT" \
  "$PY" - <<'PY' 2>/dev/null || echo "$DEFAULT_MODEL $DEFAULT_PORT on mlx"
import json, os
from urllib.parse import urlparse
cfg = {}
try:
    with open(os.environ["CONFIG"]) as f:
        cfg = json.load(f)
except Exception:
    pass
model = cfg.get("llm_model") or os.environ["DEFAULT_MODEL"]
base = cfg.get("llm_base_url", "")
# While CODEC answers from a cloud model, config names the cloud endpoint. This
# server must still load the local model CODEC comes back to (llm_local_restore,
# written by the cloud switch), never the cloud model id.
restore = cfg.get("llm_local_restore")
host = (urlparse(base).hostname or "").lower()
if (isinstance(restore, dict) and restore.get("llm_model")
        and host not in ("", "localhost", "127.0.0.1", "::1", "0.0.0.0")):
    model = restore["llm_model"]
    base = restore.get("llm_base_url") or ""
try:
    port = urlparse(base).port or int(os.environ["DEFAULT_PORT"])
except Exception:
    port = int(os.environ["DEFAULT_PORT"])
pin = "off" if cfg.get("model_pin") is False else "on"
engine = "mlx"
need_mb = 0   # 0: start without looking at the memory
entries = cfg.get("extra_models")
for em in entries if isinstance(entries, list) else []:
    if isinstance(em, dict) and em.get("id") == model and em.get("engine") == "splash":
        engine = "splash"
        size = em.get("size_gb")
        if isinstance(size, (int, float)) and size > 0 and cfg.get("model_wait_for_room") is not False:
            need_mb = int((size + 12) * 1000)   # 12 GB: its working memory, macOS and the other apps
print(model, port, pin, engine, need_mb)
PY
)"

[ -n "${MODEL:-}" ] || MODEL="$DEFAULT_MODEL"
[ -n "${PORT:-}" ] || PORT="$DEFAULT_PORT"

# The Mac's memory minus everything locked, in MB: no app can give more than that
# back. Empty when it cannot be read.
room_mb() {
  { PATH="$PATH:/usr/sbin:/usr/bin"; sysctl -n hw.memsize; vm_stat; } 2>/dev/null | awk '
    NR == 1 { total = $1 }
    /page size of/ { for (i = 1; i < NF; i++) if ($i == "of") page = $(i + 1) }
    /^Pages wired down:/ { wired = $4 + 0 }
    END { if (total > 0 && page > 0 && wired > 0) printf "%d", (total - wired * page) / 1000000 }' || true
}

# Loading 24 GB into a Mac without room locks it up: the graphics commands time out,
# the server exits, PM2 starts it again and it loads again (219 times on 30 and 31 Dec
# 2026, docs/MEMORY-STUCK-DESIGN.md). So wait here until there is room. The first ten
# looks are quick and silent: after a restart the old copy is still giving its memory
# back. After that WAIT_FILE, written at every look, tells CODEC why the port is closed.
wait_for_room() {
  local need="$1" file="${CODEC_MODEL_WAIT_PATH:-$HOME/.codec/model_waiting.json}" looks=0 room
  while room="$(room_mb)"; [ -n "$room" ] && [ "$room" -lt "$need" ]; do
    looks=$((looks + 1))
    if [ "$looks" -le 10 ]; then
      sleep "${CODEC_MODEL_WAIT_S:-3}"
      continue
    fi
    [ "$looks" -ne 11 ] || echo "start_model_server: not enough memory, waiting: $room MB is not locked, $need MB needed" >&2
    (umask 077; printf '{"room_gb": %d.%d, "need_gb": %d.%d}\n' $((room / 1000)) $((room % 1000 / 100)) \
      $((need / 1000)) $((need % 1000 / 100)) > "$file.new" && mv -f "$file.new" "$file") || true
    sleep "${CODEC_MODEL_WAIT_S:-30}"
  done
  rm -f "$file"
}

# Splash (docs/SPLASH-ENGINE-DESIGN.md): only for an extra_models entry with
# "engine": "splash". It serves one model and answers 404 for any other, so it
# needs no pin. No fallback to mlx here: mlx_vlm cannot serve this id, and a
# failed start makes the model switch go back to the previous model.
# --max-cache-disk 0 keeps conversations off the disk. --default-reasoning-effort
# none: like mlx_vlm, a request that does not ask for thinking gets none.
if [ "${ENGINE:-mlx}" = "splash" ]; then
  SPLASH="${CODEC_SPLASH_BIN:-/opt/homebrew/bin/splash-m1}"
  IDLE="${MODEL_IDLE_UNLOAD_MIN:-0}"
  [[ "$IDLE" =~ ^[1-9][0-9]*$ ]] && IDLE="${IDLE}m" || IDLE="off"
  echo "start_model_server: engine=splash bin=$SPLASH model=$MODEL port=$PORT host=$HOST idle=$IDLE" >&2
  if [ ! -x "$SPLASH" ]; then
    echo "start_model_server: Splash is not installed at $SPLASH; pick another model in CODEC" >&2
    exit 1
  fi
  [ -z "${CODEC_LAUNCHER_DRY_RUN:-}" ] || exit 0
  [ "${NEED_MB:-0}" -eq 0 ] || wait_for_room "$NEED_MB"
  exec "$SPLASH" serve --model "$MODEL" --host "$HOST" --port "$PORT" --offline --no-webui \
    --max-cache-disk 0 --max-memory 32G --max-context 128K --strict-thinking --idle-release "$IDLE" \
    --default-reasoning-effort none
fi

# The pin wrapper ships next to this script; an app built before it has none.
PIN_SCRIPT="$HERE/mlx_pinned_server.py"
if [ "${PIN:-on}" = "off" ]; then
  PIN="off"
elif [ -f "$PIN_SCRIPT" ]; then
  PIN="on"
else
  PIN="missing"
fi

echo "start_model_server: python=$PY model=$MODEL port=$PORT host=$HOST pin=$PIN" >&2
[ -z "${CODEC_LAUNCHER_DRY_RUN:-}" ] || exit 0   # tests: print the choice, start nothing
if [ "$PIN" = "on" ]; then
  exec "$PY" "$PIN_SCRIPT" --model "$MODEL" --port "$PORT" --host "$HOST"
fi
exec "$PY" -m mlx_vlm.server --model "$MODEL" --port "$PORT" --host "$HOST"
