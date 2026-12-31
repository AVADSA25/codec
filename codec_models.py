"""Runtime LLM model switching.

CODEC serves every local model from ONE `mlx_vlm.server` on :8083. That server
resolves the model per request (`get_cached_model(openai_request.model)`), so a
switch needs no second server — only a different `model` field.

**A switch restarts the PM2 process rather than swapping in-place.** In-place
swapping works, but the server does not give the freed memory back: repeated
switching grew it to 52 GB (measured) against a 19 GB model. A recording is
exactly the wrong moment to discover that, and a fresh process is the only
reliable way to reclaim it. Two things make the leak easy to miss:

- PM2's `max_memory_restart` guard cannot see it. PM2 measures RSS, and MLX
  allocates GPU-backed memory that never appears there — the server reads ~60 MB
  of RSS while holding 20 GB. `footprint -p <pid>` (`phys_footprint`) is the only
  honest measure.
- A restart is nearly free. `scripts/start_model_server.sh` preloads the active
  model during FastAPI's lifespan, and uvicorn does not bind the port until
  lifespan finishes — so "port accepts a connection" already means "model
  loaded". That is what `restart_server()` waits for.

Three further consequences shape this module:

1. The server holds ONE model at a time. A switch costs a load pause (~20-60s
   for a 15-20 GB model) and two models can never be resident at once.
   Attempting to keep both loaded thrashes swap and roughly halves generation
   speed — measured.

2. If the target fails to load, the previous model is already gone and CODEC has
   NO brain. That is why `set_active()` probes after switching and reverts to the
   previous model when the probe fails. A bad switch must never leave the box
   mute.

3. The restart is best-effort, never load-bearing. Where PM2 is absent (tests,
   a hand-started server, CI) `restart_server()` reports failure and the switch
   proceeds in-place exactly as before — `probe()` forces the load either way.
   Losing the memory reclaim is a worse outcome than losing the switch.
   On a buyer's Mac (launchd, no PM2) a switch restarts the model LaunchAgent
   instead: `restart_for_switch()` -> `restart_launchd()` (P-039 part 2,
   docs/LAUNCHD-MODEL-RESTART-DESIGN.md).

The chat handler re-reads ~/.codec/config.json on every request, so writing
`llm_model` there takes effect on the next message.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional

import codec_cloud_models
import codec_portable
from codec_jsonstore import atomic_write_json, lock_fd, unlock_fd

from codec_config_path import config_path  # where config.json is (CODEC_CONFIG_PATH in tests)
HF_CACHE = os.path.expanduser("~/.cache/huggingface/hub")

# The model a FRESH install actually has. packaging/macos/models.json fetches
# Qwen2.5-7B as the bundled tier; this used to name the 20 GB Qwen3.6-35B, which
# no new install ever downloads — so every first chat on a buyer's Mac failed
# with a model-not-found. The developer's machine had both, so it looked fine.
# tests/test_setup_connect.py::test_defaults_match_reality pins these together.
DEFAULT_MODEL = "mlx-community/Qwen2.5-7B-Instruct-4bit"
DEFAULT_BASE_URL = "http://localhost:8083/v1"

# Every other default model id CODEC sends lives here (P-057, docs/MODEL-RESOLVE-DESIGN.md):
# callers ask resolve(role) or default_for(role) instead of writing a hub id.
# role -> (config key or None, default id). chat, agent and plan share llm_model today.
_ROLES: Dict[str, tuple] = {
    "chat": ("llm_model", DEFAULT_MODEL),
    "agent": ("llm_model", DEFAULT_MODEL),
    "plan": ("llm_model", DEFAULT_MODEL),
    "voice": ("voice_model", DEFAULT_MODEL),   # unset: the model the local server holds (P-013)
    "vision": ("vision_model", "mlx-community/Qwen2.5-VL-7B-Instruct-4bit"),   # qwen-vl-7b in models.json
    "ui_tars": ("ui_tars_model", "mlx-community/UI-TARS-1.5-7B-4bit"),
    "stt": ("stt_model", "mlx-community/whisper-large-v3-turbo"),
    "tts": ("tts_model", "mlx-community/Kokoro-82M-bf16"),
    "research": (None, "mlx-community/Qwen3.6-35B-A3B-4bit"),
}

# Deep Research (codec_agents): UI key -> the id it names when the local server holds no
# strong general model.
RESEARCH_MODELS: Dict[str, str] = {
    "35b": _ROLES["research"][1],
    "27b": "mlx-community/Qwen3.8-27B-4bit",
}
RESEARCH_MIN_B = 27   # billions of parameters; smaller models and voice fine-tunes invent facts


def _research_ready(model: str) -> bool:
    """A hub id (not a local fine-tune folder) whose name says at least RESEARCH_MIN_B."""
    size = re.search(r"(?<![\w.])(\d+)b(?![a-z0-9])", model, re.I)
    return not model.startswith(("/", "~")) and bool(size) and int(size[1]) >= RESEARCH_MIN_B


def research_model(key: str, cfg: Optional[Dict[str, Any]] = None) -> str:
    """The id Deep Research sends for a UI key ("35b" / "27b"; KeyError when unknown).

    The local server holds one model and refuses every other id, so this is the model
    it holds whenever that one is strong enough. No list of ids: a list broke Deep
    Research on the last two model switches (11 and 28 Dec 2026)."""
    fallback = RESEARCH_MODELS[key]
    if codec_portable.WINDOWS:
        return get_active(cfg)  # these are Mac models: there it is the one the owner named
    held = local_server_model(cfg)[1]
    return held if _research_ready(held) else fallback

# Models CODEC ships or offers that read text only (packaging/macos/models.json, kind "llm"
# without image input): codec_vision sends them no screenshot.
TEXT_ONLY_MODELS = frozenset({DEFAULT_MODEL})

# PM2 process that serves the models. Overridable via config.json so a second
# machine with a different service name does not need a code change.
DEFAULT_PM2_PROCESS = "qwen3.6"

# How long to wait for the restarted server to accept connections. Generous on
# purpose: the port does not open until the model finishes preloading, and a
# 20 GB checkpoint on a cold page cache is the slow case.
_RESTART_READY_TIMEOUT = 300.0

# How long to wait for PM2 to report a NEW pid. Only covers process teardown and
# respawn, not the model load, so it is short.
_RESTART_RESPAWN_TIMEOUT = 30.0

# Local dirs that are not general chat models. Speech, vision-only and
# GUI-grounding checkpoints are served on their own paths and must never appear
# in a chat model picker.
_NON_CHAT = ("whisper", "kokoro", "-tts-", "ui-tars", "nanollava", "embed",
             "flux", "bge", "rerank", "stable-diffusion", "clip", "vae",
             "sdxl", "musicgen", "parakeet")

# CODEC serves MLX checkpoints from one mlx_vlm.server; anything outside the
# mlx-community namespace (torch weights, diffusion models, embedding models)
# cannot be loaded by it and must not be offered as a chat model.
_REQUIRED_PREFIX = "mlx-community/"

# A HF cache dir exists as soon as anything is fetched — including a bare
# metadata stub of a few KB. Only treat a model as usable when real weights are
# on disk, otherwise the picker offers models that cannot load.
_MIN_WEIGHT_BYTES = 500 * 1024 * 1024


def _load_config() -> Dict[str, Any]:
    try:
        with open(config_path(), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _friendly(model_id: str) -> str:
    if codec_portable.WINDOWS:
        model_id = model_id.replace("\\", "/")  # some servers name a model by its file: C:\models\name.gguf
    return model_id.split("/")[-1].replace("-4bit", "").replace("-", " ")


def _snapshot_bytes(cache_dir: str) -> int:
    """Size of the newest snapshot only.

    A HF cache dir can hold several revisions whose files hard/sym-link into a
    shared blobs/ store; summing the whole tree double-counts them (Qwen3.6
    reported 40.8 GB for a 19 GB model). Measure one revision, and resolve each
    file to its blob so a symlink is not counted as 0 bytes.
    """
    snaps = os.path.join(cache_dir, "snapshots")
    try:
        revs = [os.path.join(snaps, d) for d in os.listdir(snaps)]
        revs = [d for d in revs if os.path.isdir(d)]
        newest = max(revs, key=os.path.getmtime)
    except (OSError, ValueError):
        return 0
    total = 0
    for fn in os.listdir(newest):
        if not fn.endswith(".safetensors"):
            continue
        try:
            total += os.stat(os.path.realpath(os.path.join(newest, fn))).st_size
        except OSError:
            pass
    return total


def discover_local() -> List[Dict[str, Any]]:
    """Chat-capable models with real weights in the local HF cache."""
    out: List[Dict[str, Any]] = []
    if codec_portable.WINDOWS:                       # the one its own server holds, when the way back leads there
        import codec_win_llm
        if codec_win_llm.chosen(_load_config()) and not codec_win_llm.missing():
            out.append({"id": codec_win_llm.MODEL_ID, "label": "Qwen3 VL 4B", "size_gb": round(codec_win_llm.size() / 1e9, 1)})
    try:
        entries = sorted(os.listdir(HF_CACHE))
    except OSError:
        return out
    for entry in entries:
        if not entry.startswith("models--"):
            continue
        model_id = entry[len("models--"):].replace("--", "/")
        if not model_id.startswith(_REQUIRED_PREFIX):
            continue
        low = model_id.lower()
        if any(tok in low for tok in _NON_CHAT):
            continue
        size = _snapshot_bytes(os.path.join(HF_CACHE, entry))
        if size < _MIN_WEIGHT_BYTES:
            continue  # metadata-only stub
        out.append({"id": model_id, "label": _friendly(model_id),
                    "size_gb": round(size / 1e9, 1)})
    return out


def _extra_models(cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Operator-declared models that discovery cannot find on its own.

    `discover_local()` only surfaces `mlx-community/` checkpoints sitting in the
    HF cache. A locally fine-tuned/fused model lives at an arbitrary path and has
    no such namespace, so it would never appear in the picker. `extra_models` in
    config.json lets the operator register one explicitly:

        "extra_models": [
          {"id": "/abs/path/to/model", "label": "Fred (Gutenberg 4B)", "size_gb": 2.1}
        ]

    The `id` is passed verbatim as the OpenAI `model` field, so the mlx server
    loads it by path exactly as it loads a hub id. `label`/`size_gb` are optional.
    Malformed entries are skipped rather than breaking the whole picker.
    """
    raw = cfg.get("extra_models")
    out: List[Dict[str, Any]] = []
    if not isinstance(raw, list):
        return out
    for item in raw:
        if not isinstance(item, dict):
            continue
        mid = item.get("id")
        if not isinstance(mid, str) or not mid:
            continue
        entry: Dict[str, Any] = {"id": mid, "label": item.get("label") or _friendly(mid)}
        size = item.get("size_gb")
        entry["size_gb"] = size if isinstance(size, (int, float)) else None
        if codec_cloud_models.entry_for_id(mid, cfg) is not None:
            # A `base_url` off this Mac makes it a cloud model (codec_cloud_models):
            # switching to it rewrites config, it never touches the local server.
            entry["cloud"] = True
        out.append(entry)
    return out


def model_extras(model_id: Optional[str] = None,
                 config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Per-model overrides declared alongside an `extra_models` entry.

    A locally fine-tuned model is not a drop-in for the everyday one: CODEC's
    operator prompt turns a 4B persona model into a skill-dispatcher (measured:
    it answered a philosophy question with two [SKILL:web_search] tags and
    nothing else), and MLX sampling knobs that a 35B does not need — notably
    repetition_penalty — are what keep a small model from collapsing into a
    refrain. So an entry may carry:

        {"id": "...", "label": "...",
         "system_prompt_file": "~/path/persona.txt",   # or "system_prompt": "..."
         "sampling": {"repetition_penalty": 1.2, "repetition_context_size": 512}}

    Returns {"system_prompt": str|None, "sampling": dict}. Never raises: a bad
    path or malformed entry degrades to "no override" rather than breaking chat.
    """
    cfg = config if config is not None else _load_config()
    mid = model_id or get_active(cfg)
    out: Dict[str, Any] = {"system_prompt": None, "sampling": {}, "no_think": False}
    for em in (cfg.get("extra_models") or []):
        if not isinstance(em, dict) or em.get("id") != mid:
            continue
        sp = em.get("system_prompt")
        path = em.get("system_prompt_file")
        if not sp and isinstance(path, str) and path:
            try:
                with open(os.path.expanduser(path)) as f:
                    sp = f.read().strip()
            except OSError:
                sp = None
        if isinstance(sp, str) and sp.strip():
            out["system_prompt"] = sp.strip()
        sampling = em.get("sampling")
        if isinstance(sampling, dict):
            out["sampling"] = {k: v for k, v in sampling.items()
                               if isinstance(k, str) and isinstance(v, (int, float, str, bool))}
        # A reformat/persona fine-tune that should answer directly (no <think>
        # block) declares `"no_think": true`. Chat forces enable_thinking=False;
        # the bridge path is already thinking-off via codec_llm.
        out["no_think"] = bool(em.get("no_think", False))
        break
    return out


def native_thinking(model_id: Optional[str],
                    config: Optional[Dict[str, Any]] = None) -> bool:
    """True for a model that thinks natively and stops at a `thinking_budget`
    (docs/QWEN4-LIMITS-DESIGN.md): an id containing "qwen4" (case ignored, the #651
    rule), or an `extra_models` entry with `"native_thinking": true`. Never raises."""
    if not isinstance(model_id, str) or not model_id:
        return False
    if "qwen4" in model_id.lower():
        return True
    try:
        cfg = config if config is not None else _load_config()
        for em in (cfg.get("extra_models") or []):
            if isinstance(em, dict) and em.get("id") == model_id:
                return em.get("native_thinking") is True
    except Exception:
        return False
    return False


def is_splash(model_id: Optional[str], config: Optional[Dict[str, Any]] = None) -> bool:
    """True for an `extra_models` entry with `"engine": "splash"`: the launcher serves it
    with Splash, not mlx_vlm (docs/SPLASH-ENGINE-DESIGN.md). Never raises."""
    try:
        cfg = config if config is not None else _load_config()
        return any(isinstance(em, dict) and em.get("id") == model_id and em.get("engine") == "splash"
                   for em in (cfg.get("extra_models") or []))
    except Exception:
        return False


def _visible_ids(cfg: Dict[str, Any]) -> Optional[set]:
    """Optional operator allowlist: `models_visible` in config.json.

    Discovery finds every loadable chat model on disk, which includes ones the
    operator does not want offered (an older generation, a vision checkpoint kept
    only because skills/screenshot_text.py hardcodes it). Listing it here hides
    it from the picker WITHOUT deleting weights that other code paths still use.
    Absent or empty -> show everything discovered.
    """
    raw = cfg.get("models_visible")
    if isinstance(raw, list) and raw:
        return {str(x) for x in raw}
    return None


def get_active(config: Optional[Dict[str, Any]] = None) -> str:
    cfg = config if config is not None else _load_config()
    return cfg.get("llm_model") or DEFAULT_MODEL


def _base_url(cfg: Dict[str, Any]) -> str:
    return cfg.get("llm_base_url", DEFAULT_BASE_URL).rstrip("/")


def list_models() -> Dict[str, Any]:
    """Registry for the picker: local models, annotated from config, plus the
    active one. `roles` in config.json:model_roles maps id -> human purpose."""
    cfg = _load_config()
    roles = cfg.get("model_roles", {}) if isinstance(cfg.get("model_roles"), dict) else {}
    active = get_active(cfg)
    if codec_portable.WINDOWS and not cfg.get("llm_model"):
        active = ""  # the default is a Mac model: nothing is in use there until the owner names one
    models = discover_local()
    allow = _visible_ids(cfg)
    if allow:
        # The active model is always shown, even if it was removed from the
        # allowlist — hiding what CODEC is currently running would be a lie.
        models = [m for m in models if m["id"] in allow or m["id"] == active]
    for em in _extra_models(cfg):
        # Operator-declared: bypass the discovery allowlist, exactly as the
        # active model does — hiding a model the operator explicitly registered
        # would be a lie.
        if not any(m["id"] == em["id"] for m in models):
            models.append(em)
    for m in models:
        m["role"] = roles.get(m["id"], "")
        m["active"] = (m["id"] == active)
        if m.get("cloud"):
            m["role"] = _cloud_role(m["id"], m["role"], cfg)
    if active and not any(m["id"] == active for m in models):
        # Active model isn't on disk (or was pruned) — still show it as active.
        models.insert(0, {"id": active, "label": _friendly(active), "size_gb": None,
                          "role": roles.get(active, ""), "active": True})
    return {"active": active, "models": models}


# ── How much of a chat one model can take (docs/CHAT-CONTEXT-WINDOW-DESIGN.md) ──
# The engine says it in GET /v1/models (Splash: `max_model_len`); asked at most every
# ten minutes per model, every 30 s while there is no answer. A GET never wakes the model.
_CONTEXT_FRESH_S = 600.0
_CONTEXT_RETRY_S = 30.0
_context_seen: Dict[tuple, tuple] = {}      # (server, model id) -> (asked at, tokens or None)


def _whole(value: Any) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _served_context(base: str, model_id: str) -> Optional[int]:
    """`max_model_len` of `model_id` as the server at `base` states it, or None."""
    try:
        with urllib.request.urlopen(base.rstrip("/") + "/models", timeout=1.5) as resp:
            rows = json.loads(resp.read(1_000_000)).get("data")
        for row in rows if isinstance(rows, list) else []:
            if isinstance(row, dict) and row.get("id") == model_id:
                return _whole(row.get("max_model_len"))
    except Exception:
        return None
    return None


def context_limit(model_id: str, config: Optional[Dict[str, Any]] = None) -> Optional[int]:
    """The most tokens `model_id` can take, prompt and answer together, or None when nobody
    says. A cloud model: `context_tokens` on its `extra_models` entry. A local one: what the
    engine states, else that same field. Blocking (a short local GET): call it off the loop."""
    cfg = config if config is not None else _load_config()
    stated = next((_whole(em.get("context_tokens")) for em in (cfg.get("extra_models") or [])
                   if isinstance(em, dict) and em.get("id") == model_id), None)
    if codec_cloud_models.entry_for_id(model_id, cfg) is not None:
        return stated
    base, _ = local_server_model(cfg)
    if not codec_cloud_models.is_local_url(base):
        return stated
    key, now = (base, model_id), time.monotonic()
    asked, tokens = _context_seen.get(key, (None, None))
    if asked is None or now - asked > (_CONTEXT_FRESH_S if tokens else _CONTEXT_RETRY_S):
        tokens = _served_context(base, model_id) or tokens     # no answer: the last one stands
        _context_seen[key] = (now, tokens)
    return tokens or stated


def _cloud_role(model_id: str, role: str, cfg: Dict[str, Any]) -> str:
    """Picker text for a cloud model: its role plus this month's spend, so the
    cost is visible where the switch is made."""
    entry = codec_cloud_models.entry_for_id(model_id, cfg)
    if entry is None:
        return role
    spend = (f"${codec_cloud_models.spent_usd(model_id):.2f} of "
             f"${codec_cloud_models.cap_usd(entry):g} this month")
    return f"{role} · {spend}" if role else f"cloud · {spend}"


def probe(model_id: str, timeout: float = 240.0,
          base_url: Optional[str] = None) -> tuple[bool, str]:
    """Force the server to load `model_id` with a 1-token request.

    Returns (ok, detail). This is what makes a switch safe: it surfaces a load
    failure while we still know which model to fall back to. A cloud model gets
    a short real request with its own key instead (codec_cloud_models.probe).
    """
    cfg = _load_config()
    entry = codec_cloud_models.entry_for_id(model_id, cfg)
    if entry is not None:
        return codec_cloud_models.probe(entry, timeout=min(timeout, 30.0))
    base = base_url or _base_url(cfg)
    if codec_portable.WINDOWS and not codec_cloud_models.is_local_url(base):
        # The owner's own address: asked the way chat asks it, with its key.
        return codec_cloud_models.probe({"id": model_id, "base_url": base}, timeout=min(timeout, 30.0))
    url = base + "/chat/completions"
    body = json.dumps({
        "model": model_id,
        "messages": [{"role": "user", "content": "ok"}],
        "max_tokens": 1, "temperature": 0,
    }).encode()
    req = urllib.request.Request(url, data=body,
                                 headers={"Content-Type": "application/json"})
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp.read()
        return True, f"loaded in {time.time() - t0:.1f}s"
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8", "replace")[:200]
        except Exception:
            pass
        return False, f"HTTP {e.code}: {detail}"
    except Exception as e:  # timeout, connection refused, ...
        return False, f"{type(e).__name__}: {e}"


# ── The model the local server holds (P-013, docs/VOICE-VISION-LOADED-MODEL-DESIGN.md) ──
# The server holds one model; a request naming another makes it unload the one
# it has. Callers without a model of their own name the one config says it holds.

_HUB_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*")
_LOCAL_SERVER_HOSTS = {"localhost", "127.0.0.1", "::1", "0.0.0.0"}


def local_server_model(cfg: Optional[Dict[str, Any]] = None) -> tuple[str, str]:
    """(base_url, model) the local model server holds, by config: `llm_model`,
    the hub id the launcher preloads, or while chat is on a registered cloud
    model the local model it stands in for (`llm_local_restore`)."""
    c = cfg if cfg is not None else _load_config()
    return codec_cloud_models.local_only(
        str(c.get("llm_base_url") or DEFAULT_BASE_URL).rstrip("/"), get_active(c), c)


def same_server(a: Any, b: Any) -> bool:
    """True when two base URLs name the same server (host and port; the
    loopback names count as one host)."""
    try:
        pa, pb = urllib.parse.urlparse(str(a or "")), urllib.parse.urlparse(str(b or ""))
        keys = []
        for p in (pa, pb):
            host = (p.hostname or "").lower()
            if not host:
                return False
            keys.append(("localhost" if host in _LOCAL_SERVER_HOSTS else host,
                         p.port or (443 if p.scheme == "https" else 80)))
    except ValueError:
        return False
    return keys[0] == keys[1]


def vision_model(cfg: Dict[str, Any], vision_base_url: str, default: str) -> str:
    """The model a local vision request names: `vision_model` when config sets
    one; otherwise, when vision goes to the chat model's server, the model that
    server holds; otherwise `default` (a separate vision server)."""
    pinned = cfg.get("vision_model")
    if isinstance(pinned, str) and pinned:
        return pinned
    base, model = local_server_model(cfg)
    return model if same_server(vision_base_url, base) else default


def default_for(role: str) -> str:
    """The built-in default model id for `role` (see _ROLES), config not read.
    Raises ValueError for an unknown role."""
    try:
        return _ROLES[role][1]
    except KeyError:
        raise ValueError(f"unknown model role: {role!r}") from None


def resolve(role: str, cfg: Optional[Dict[str, Any]] = None) -> str:
    """The model id a caller with `role` sends (P-057, docs/MODEL-RESOLVE-DESIGN.md).

    The role's config key when it holds a non-empty string, byte for byte; else
    for "voice" the model the local server holds (P-013); else default_for(role).
    `cfg` is the config the caller already read; None reads config.json.
    """
    default = default_for(role)
    key = _ROLES[role][0]
    if key is None:
        return default
    c = cfg if cfg is not None else _load_config()
    value = c.get(key)
    if isinstance(value, str) and value:
        return value
    if role == "voice":
        return local_server_model(c)[1]
    return default


def health_model(base_url: Optional[str] = None, timeout: float = 2.0) -> Optional[str]:
    """`loaded_model` from GET /health on the local model server, or None.

    Only a comparison value: no caller sends it. A server off this Mac is not
    asked, and anything but a plain hub id (a snapshot path, a URL, more than
    200 characters, not a string) counts as unknown.
    """
    base = base_url or _base_url(_load_config())
    if not codec_cloud_models.is_local_url(base):
        return None
    try:
        p = urllib.parse.urlparse(base)
        cfg = _load_config()
        server, model = local_server_model(cfg)
        if is_splash(model, cfg) and same_server(base, server):
            # Splash serves one fixed model (404 for any other id); /health does not name it.
            with urllib.request.urlopen(f"{p.scheme}://{p.netloc}/status", timeout=timeout) as resp:
                weights = json.loads(resp.read().decode("utf-8", "replace")).get("weights")
            return model if isinstance(weights, dict) and weights.get("released") is False else None
        with urllib.request.urlopen(f"{p.scheme}://{p.netloc}/health", timeout=timeout) as resp:
            loaded = json.loads(resp.read(65536).decode("utf-8", "replace")).get("loaded_model")
    except Exception:
        return None
    if (isinstance(loaded, str) and len(loaded) <= 200 and ".." not in loaded
            and _HUB_ID_RE.fullmatch(loaded)):
        return loaded
    return None


def note_swap(model_id: str, base_url: Optional[str] = None, caller: str = "",
              correlation_id: Optional[str] = None) -> bool:
    """One `model_swap` warning audit line when the local server holds another
    model than `model_id`, the id the caller is about to send. True when it
    wrote one; nothing when they match or /health cannot be read."""
    loaded = health_model(base_url)
    if loaded is None or loaded == model_id:
        return False
    try:
        from codec_audit import audit
        audit(event="model_swap", source="codec-models", outcome="warning", level="warning",
              message="a call names another model than the model server holds",
              correlation_id=correlation_id,
              extra={"caller": caller, "requested": str(model_id)[:200], "loaded": loaded})
    except Exception:
        return False
    return True


def _pm2_process_name(cfg: Optional[Dict[str, Any]] = None) -> str:
    c = cfg if cfg is not None else _load_config()
    return str(c.get("model_pm2_process") or DEFAULT_PM2_PROCESS)


def _host_port(cfg: Dict[str, Any]) -> tuple[str, int]:
    parsed = urllib.parse.urlparse(_base_url(cfg))
    return parsed.hostname or "localhost", parsed.port or 8083


def _is_listening(host: str, port: int, timeout: float = 1.5) -> bool:
    """Bare TCP connect — the readiness signal, not an HTTP call.

    Same reasoning as the #308 heartbeat fix: a socket that accepts a connection
    proves the process is up without asking it to do any work. Here it proves
    more, because uvicorn binds only after FastAPI's lifespan (and therefore the
    model preload) has finished.
    """
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _pm2_pid(name: str) -> Optional[int]:
    """Current pid of a PM2 process, or None if pm2 or the process is absent."""
    pm2 = shutil.which("pm2")
    if not pm2:
        return None
    try:
        out = subprocess.run([pm2, "jlist"], capture_output=True, text=True,
                             timeout=20).stdout
        for proc in json.loads(out):
            if proc.get("name") == name:
                env = proc.get("pm2_env") or {}
                if env.get("status") != "online":
                    return None
                return proc.get("pid") or None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return None


def restart_server(process: Optional[str] = None,
                   ready_timeout: float = _RESTART_READY_TIMEOUT) -> tuple[bool, str]:
    """Switch the model server STOP-then-START so only one model is ever resident.

    Returns (ok, detail). Never raises: a failure here downgrades the switch to
    the old in-place behaviour rather than aborting it.

    Why not `pm2 restart`: restart overlaps the old and new processes — the old
    MLX server still holds its weights (~17-20 GB of unified memory) while the
    new one allocates the next model, so for a few seconds BOTH the 27B and the
    35B are resident. On a 64 GB Mac Studio that peak is survivable but wrong,
    and it is exactly what another session observed. So: STOP the old process,
    WAIT until it is gone and its port is free (weights released), THEN START
    the new one. One model is loaded at a time, by construction.
    """
    cfg = _load_config()
    name = process or _pm2_process_name(cfg)
    host, port = _host_port(cfg)

    pm2 = shutil.which("pm2")
    if not pm2:
        return False, "pm2 not on PATH — switching in place"

    t0 = time.time()

    # 1. STOP the old server and wait for it to actually exit. The model's
    #    unified-memory footprint is freed only when the process dies, so the
    #    port closing + PM2 reporting it offline is our "weights released" signal.
    try:
        subprocess.run([pm2, "stop", name], capture_output=True, text=True, timeout=60)
    except subprocess.SubprocessError as e:
        return False, f"pm2 stop {name} failed: {type(e).__name__}: {e}"

    gone_deadline = time.time() + _RESTART_RESPAWN_TIMEOUT
    while time.time() < gone_deadline:
        # _pm2_pid returns None once status != online; port must also be free so
        # we do not start the new process while the old still holds the weights.
        if _pm2_pid(name) is None and not _is_listening(host, port):
            break
        time.sleep(0.5)
    else:
        return False, (f"{name} did not release within "
                       f"{_RESTART_RESPAWN_TIMEOUT:.0f}s of stop — not starting a "
                       f"second copy on top of it")

    # 2. START the new server (config already points at the new model, so its
    #    lifespan preload loads only that one). `pm2 restart` is the verb that
    #    accepts a bare process name — on a stopped app it starts it.
    try:
        r = subprocess.run([pm2, "restart", name, "--update-env"],
                           capture_output=True, text=True, timeout=60)
    except subprocess.SubprocessError as e:
        return False, f"pm2 start {name} failed: {type(e).__name__}: {e}"
    if r.returncode != 0:
        err = (r.stderr or r.stdout or "").strip().replace("\n", " ")[:200]
        return False, f"pm2 start {name} exited {r.returncode}: {err}"

    # 3. Wait for the new process to come online and bind the port (uvicorn binds
    #    only after the FastAPI lifespan preload finishes).
    deadline = time.time() + ready_timeout
    while time.time() < deadline:
        if _pm2_pid(name) is not None and _is_listening(host, port):
            return True, f"{name} stop-then-start, serving in {time.time() - t0:.1f}s"
        time.sleep(1.0)
    return False, f"{name} started but {host}:{port} never opened within {ready_timeout:.0f}s"


# ── Buyer Mac: the model LaunchAgent (P-039 part 2, docs/LAUNCHD-MODEL-RESTART-DESIGN.md) ──
# Where launchd runs the fleet (the .app) there is no PM2. A switch restarts exactly one job,
# the model server's LaunchAgent, with `launchctl kickstart -k`: launchd stops the running copy
# before it starts the job again and never runs two copies of one job, so the old model's
# memory is released before the new one loads. The label comes from the shipped services list
# and must equal the known one; config.json is never read for it.

LAUNCHD_MODEL_LABEL = "ai.avadigital.codec.qwen3.6"
_LAUNCHD_LABEL_PREFIX = "ai.avadigital.codec."
_LAUNCHD_MODEL_LABEL_RE = re.compile(re.escape(LAUNCHD_MODEL_LABEL))   # prefix + the known name
_MODEL_SERVER_SCRIPT = "scripts/start_model_server.sh"
_LAUNCHCTL = "/bin/launchctl"
_LAUNCHCTL_TIMEOUT_S = 60
# Contents/Resources/services.json, next to Resources/app where this file runs in the .app.
SERVICES_JSON = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                             "services.json")


def _supervisor_kind(cfg: Optional[Dict[str, Any]] = None) -> str:
    """'pm2', 'launchd' or 'windows' (codec_supervisor.kind, P-032); 'pm2' when it cannot tell."""
    try:
        import codec_supervisor
        return codec_supervisor.kind(cfg if cfg is not None else _load_config())
    except Exception:
        return "pm2"


def restart_for_switch() -> tuple[bool, str]:
    """The restart a model switch asks for. Under PM2 (the Studio, any checkout) it is
    `restart_server()`, unchanged; where launchd runs the fleet, the model LaunchAgent.
    On Windows CODEC's own server holds one model for good: it is started when it is off."""
    kind = _supervisor_kind()
    if kind == "launchd":
        return restart_launchd()
    if kind == "windows":
        import codec_win_llm
        if not codec_win_llm.chosen(_load_config()):
            return False, "windows: the chat address is not CODEC's own server, nothing was restarted"
        return False, "windows: the server of this PC is up" if codec_win_llm.start() else "windows: it did not start"
    return restart_server()


def launchd_model_label(services_path: Optional[str] = None) -> tuple[Optional[str], str]:
    """(label, "") for the model server's LaunchAgent, or (None, reason code).

    The label is built from the one service in the shipped services list that runs
    scripts/start_model_server.sh and must equal LAUNCHD_MODEL_LABEL exactly.
    """
    try:
        with open(services_path or SERVICES_JSON, encoding="utf-8") as f:
            apps = json.load(f)
    except (OSError, ValueError):
        return None, "no_service_list"
    if isinstance(apps, dict):
        apps = apps.get("apps")
    if not isinstance(apps, list):
        return None, "no_service_list"
    names = [a.get("name") for a in apps
             if isinstance(a, dict) and a.get("script") == _MODEL_SERVER_SCRIPT]
    if len(names) != 1 or not isinstance(names[0], str):
        return None, "not_model_label"
    label = _LAUNCHD_LABEL_PREFIX + names[0]
    if not _LAUNCHD_MODEL_LABEL_RE.fullmatch(label):
        return None, "not_model_label"
    return label, ""


def _launchctl(args: List[str]) -> tuple[int, str, str]:
    """(exit code, stdout, stderr) of one launchctl argv, never a shell. Never raises."""
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=_LAUNCHCTL_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        return -1, "", type(e).__name__
    return r.returncode, r.stdout or "", r.stderr or ""


def _launchd_pid(run, target: str) -> tuple[bool, Optional[int]]:
    """(launchd knows the job, pid when it is running) from `launchctl print` (read only)."""
    rc, out, _err = run([_LAUNCHCTL, "print", target])
    if rc != 0:
        return False, None
    try:
        import codec_supervisor
        info = codec_supervisor.parse_print(out)
    except Exception:
        return True, None
    try:
        pid = int(str(info.get("pid", "")).strip())
    except ValueError:
        pid = 0
    return True, (pid if info.get("state") == "running" and pid > 0 else None)


def _restart_audit(label: str, result: str, reason: str, seconds: float) -> None:
    """One `model_server_restarted` line per launchd restart attempt; metadata only."""
    try:
        from codec_audit import audit
        audit(event="model_server_restarted", source="codec-models",
              outcome={"ok": "ok", "refused": "warning"}.get(result, "error"),
              level="info" if result == "ok" else "warning",
              message=f"model server restart via launchd: {result}",
              extra={"supervisor": "launchd", "label": label, "result": result,
                     "reason": reason, "seconds": round(seconds, 1)})
    except Exception:
        pass


def restart_launchd(ready_timeout: float = _RESTART_READY_TIMEOUT, *, run=None,
                    uid: Optional[int] = None,
                    services_path: Optional[str] = None) -> tuple[bool, str]:
    """Restart the model server's LaunchAgent so only one model is ever resident.

    `launchctl kickstart -k gui/<uid>/<label>` for exactly the model server's label, then
    wait for a new pid and the open port. Returns (ok, detail); never raises. A failure
    leaves the switch in place (the probe loads the model), as a missing PM2 does.
    """
    t0 = time.time()
    label, reason = launchd_model_label(services_path)
    if label is None:
        _restart_audit("", "refused", reason, 0.0)
        return False, f"no model LaunchAgent label ({reason}) — switching in place"
    run = run or _launchctl
    uid = os.getuid() if uid is None else uid
    target = f"gui/{int(uid)}/{label}"
    host, port = _host_port(_load_config())

    known, old_pid = _launchd_pid(run, target)
    if not known:
        _restart_audit(label, "refused", "not_loaded", time.time() - t0)
        return False, f"{label} is not loaded in launchd — switching in place"

    rc, out, err = run([_LAUNCHCTL, "kickstart", "-k", target])
    if rc != 0:
        _restart_audit(label, "failed", "kickstart_failed", time.time() - t0)
        msg = (err or out or "").strip().replace("\n", " ")[:200]
        return False, f"launchctl kickstart {label} exited {rc}: {msg}"

    # launchd starts the new copy only once the old one has exited: a new pid means the
    # old model's memory is gone.
    gone_deadline = time.time() + _RESTART_RESPAWN_TIMEOUT
    while True:
        pid = _launchd_pid(run, target)[1]
        if pid is not None and pid != old_pid:
            break
        if time.time() >= gone_deadline:
            _restart_audit(label, "failed", "no_new_process", time.time() - t0)
            return False, (f"{label} did not come back with a new process within "
                           f"{_RESTART_RESPAWN_TIMEOUT:.0f}s of kickstart")
        time.sleep(0.5)

    # uvicorn binds the port only after the preload: an open port means the model is loaded.
    deadline = time.time() + ready_timeout
    while True:
        pid = _launchd_pid(run, target)[1]
        if pid is not None and pid != old_pid and _is_listening(host, port):
            secs = time.time() - t0
            _restart_audit(label, "ok", "", secs)
            return True, f"{label} kickstart -k, serving in {secs:.1f}s"
        if time.time() >= deadline:
            _restart_audit(label, "failed", "not_ready", time.time() - t0)
            return False, (f"{label} started but {host}:{port} never opened within "
                           f"{ready_timeout:.0f}s")
        time.sleep(1.0)


def _write_active(model_id: str) -> None:
    cfg = _load_config()
    cfg["llm_model"] = model_id
    atomic_write_json(config_path(), cfg)  # helper already writes 0600


def _enter_cloud(entry: Dict[str, Any], restore: Dict[str, Any]) -> None:
    """Point config at a cloud model. `llm_local_restore` keeps the local
    base_url and model to come back to (and for callers that must stay local,
    codec_cloud_models.local_only)."""
    cfg = _load_config()
    cfg["llm_local_restore"] = restore
    cfg["llm_base_url"] = entry["base_url"].strip().rstrip("/")
    cfg["llm_model"] = entry["id"]
    atomic_write_json(config_path(), cfg)


def _leave_cloud(model_id: str) -> Dict[str, Any]:
    """Point config back at the local server with `model_id` active. Returns
    the `llm_local_restore` record it consumed, to go back if the load fails."""
    cfg = _load_config()
    restore = cfg.pop("llm_local_restore", None)
    restore = restore if isinstance(restore, dict) else {}
    cfg["llm_base_url"] = restore.get("llm_base_url") or DEFAULT_BASE_URL
    cfg["llm_model"] = model_id
    atomic_write_json(config_path(), cfg)
    return restore


def _image_busy() -> Optional[str]:
    """Why a local model must not load now (an image job is running), or None."""
    try:
        import codec_image
        return codec_image.busy_message()
    except Exception:
        return None


def _local_server_up(base_url: str) -> bool:
    """Is the local model server answering connections? A non-local previous
    provider (AVA, custom) cannot be checked cheaply and counts as up."""
    if not codec_cloud_models.is_local_url(base_url):
        return True
    parsed = urllib.parse.urlparse(base_url)
    return _is_listening(parsed.hostname or "localhost", parsed.port or 8083)


def _switch_to_cloud(entry: Dict[str, Any], previous: str,
                     verify: bool) -> Dict[str, Any]:
    """Switch to a cloud model, keeping it only if it answers.

    The local server is left exactly as it is: the switch exists for when that
    server is down, and whatever state it is in must still be there for the
    switch back. So neither this switch nor its revert restarts anything.
    """
    cfg = _load_config()
    current = codec_cloud_models.active_entry(cfg)
    if current is None:
        restore = {"llm_base_url": cfg.get("llm_base_url") or DEFAULT_BASE_URL,
                   "llm_model": previous}
    else:  # cloud to cloud: keep the record of the local model
        restore = cfg.get("llm_local_restore")
        restore = restore if isinstance(restore, dict) else {}
    _enter_cloud(entry, restore)
    if not verify:
        return {"ok": True, "active": entry["id"], "previous": previous,
                "changed": True, "cloud": True, "detail": "switched (unverified)"}

    ok, detail = probe(entry["id"])
    if ok:
        _emit_audit(previous, entry["id"], True, detail)
        return {"ok": True, "active": entry["id"], "previous": previous,
                "changed": True, "cloud": True, "detail": detail}

    label = entry.get("label") or entry["id"]
    # A slow cloud model beats no model. When the local server is not running
    # (the reason to switch), keep the cloud model after a failure that waiting
    # can fix. A missing key, a reached cap or a rejected request still revert.
    if (current is None and codec_cloud_models.is_transient_failure(detail)
            and not _local_server_up(restore.get("llm_base_url") or DEFAULT_BASE_URL)):
        _emit_audit(previous, entry["id"], True, f"kept while slow: {detail}")
        return {"ok": True, "active": entry["id"], "previous": previous,
                "changed": True, "cloud": True, "slow": True,
                "detail": (f"{label} is slow to answer right now ({detail}); kept it "
                           f"because the local model is not running")}

    # No answer (no key, cap reached, provider down): put config back exactly
    # as it was. Nothing to reload, because nothing was unloaded.
    if current is None:
        _leave_cloud(previous)
    else:
        _enter_cloud(current, restore)
    _emit_audit(previous, entry["id"], False, detail)
    return {"ok": False, "active": previous, "attempted": entry["id"],
            "changed": False, "reverted": True,
            "error": f"{label} did not answer ({detail}) — kept {_friendly(previous)}"}


def set_active(model_id: str, verify: bool = True) -> Dict[str, Any]:
    """Switch the chat model (the model picker and every explicit switch).

    Holds the switch lock, so an automatic fallback never runs in the middle
    of it, and clears the automatic-fallback flag: the owner's pick wins.
    """
    with _switch_lock():
        r = _set_active_unlocked(model_id, verify)
        if r.get("changed"):
            _set_auto_flag(None)
    return r


def _set_active_unlocked(model_id: str, verify: bool = True) -> Dict[str, Any]:
    """Switch the chat model, verifying it loads and reverting if it does not.

    Only models discovered locally may be selected — an arbitrary string would
    unload the working model in exchange for a 404. A cloud model registered in
    `extra_models` (codec_cloud_models) is switched by config alone; see
    _switch_to_cloud.
    """
    previous = get_active()
    cfg = _load_config()
    allow = _visible_ids(cfg)
    known = {m["id"] for m in discover_local()}
    if allow:
        known &= allow            # hidden models are not switchable either
    # Operator-declared models are switchable by definition — they exist only
    # because the operator registered them (see _extra_models / list_models).
    known |= {em["id"] for em in _extra_models(cfg)}
    known |= {previous}
    if model_id not in known:
        return {"ok": False, "error": f"unknown model: {model_id}",
                "active": previous}
    if model_id == previous:
        return {"ok": True, "active": previous, "changed": False,
                "detail": "already active"}

    target = codec_cloud_models.entry_for_id(model_id, cfg)
    if target is not None:
        return _switch_to_cloud(target, previous, verify)

    if (codec_portable.WINDOWS and _supervisor_kind(cfg) == "windows"
            and (model_id.startswith(_REQUIRED_PREFIX) or is_splash(model_id, cfg))
            and codec_cloud_models.is_local_url(local_server_model(cfg)[0])):  # a Mac on the network may serve it
        return {"ok": False, "active": previous,
                "error": "This model runs only on a Mac: enter the server address and the name of another "
                         "model in Settings, under Language model."}

    # A running Create-image job holds ~35 GB; a local model load next to it
    # overflows memory (docs/CHAT-CREATE-IMAGE-DESIGN.md). Cloud switches pass.
    busy = _image_busy()
    if busy:
        return {"ok": False, "error": busy, "active": previous}

    # Coming back from a cloud model points config home first; the switch away
    # never touched the local server, so the rest is an ordinary local switch.
    from_cloud = codec_cloud_models.active_entry(cfg)
    restore = _leave_cloud(model_id) if from_cloud is not None else None
    if restore is None:
        _write_active(model_id)
    if not verify:
        # No restart either: an unverified switch is the caller asking not to
        # wait, and a restart is the longest part of the wait.
        return {"ok": True, "active": model_id, "previous": previous,
                "changed": True, "detail": "switched (unverified)"}

    # Config is written first so the restarted server preloads the NEW model.
    restarted, restart_detail = restart_for_switch()

    ok, detail = probe(model_id)
    if ok:
        _emit_audit(previous, model_id, True, detail, restarted, restart_detail)
        return {"ok": True, "active": model_id, "previous": previous,
                "changed": True, "detail": detail,
                "restarted": restarted, "restart_detail": restart_detail}

    if from_cloud is not None:
        # The local model did not load: go back to the cloud model that was
        # answering. No restart — the cloud model does not live on this Mac.
        _enter_cloud(from_cloud, restore or {})
        reverted_ok, revert_detail = probe(previous)
        _emit_audit(previous, model_id, False, detail, restarted, restart_detail)
        return {"ok": False, "active": previous, "attempted": model_id,
                "changed": False,
                "error": f"{model_id} failed to load ({detail}) — reverted to {previous}",
                "reverted": reverted_ok, "revert_detail": revert_detail,
                "restarted": restarted, "restart_detail": restart_detail}

    # Failed to load — the old model is already unloaded, so put it back and
    # warm it, otherwise CODEC answers nothing at all. Restart again on the way
    # back: the process that just failed to load a model is the last one we want
    # to keep serving from.
    _write_active(previous)
    restart_for_switch()
    reverted_ok, revert_detail = probe(previous)
    _emit_audit(previous, model_id, False, detail, restarted, restart_detail)
    return {"ok": False, "active": previous, "attempted": model_id,
            "changed": False,
            "error": f"{model_id} failed to load ({detail}) — reverted to {previous}",
            "reverted": reverted_ok, "revert_detail": revert_detail,
            "restarted": restarted, "restart_detail": restart_detail}


def _emit_audit(previous: str, requested: str, ok: bool, detail: str,
                restarted: Optional[bool] = None,
                restart_detail: str = "") -> None:
    try:
        from codec_audit import audit
        extra = {"previous": previous, "requested": requested,
                 "ok": ok, "detail": detail[:200]}
        if restarted is not None:
            # Recorded so a switch that quietly fell back to in-place — and
            # therefore did NOT reclaim memory — is visible after the fact.
            extra["restarted"] = restarted
            extra["restart_detail"] = restart_detail[:200]
        audit(event="model_switched", source="codec-models",
              outcome="ok" if ok else "error",
              level="info" if ok else "warning",
              message=f"model switch {previous} -> {requested}",
              extra=extra)
    except Exception:
        pass


# ── Automatic cloud fallback (docs/CLOUD-AUTO-FALLBACK-DESIGN.md) ────────────
# Opt-in: config.json "llm_auto_fallback" names a registered cloud entry. When
# the local model server is not listening, CODEC switches to that entry before a
# chat turn or a voice session builds its prompt (so the observer privacy gate
# sees the cloud endpoint), and the dashboard checks every 60 s. It switches
# back once the local model answers twice in a row. Any explicit switch
# (set_active) clears the flag, so a model the owner picks is never overridden.

_SWITCH_LOCK_PATH = os.path.expanduser("~/.codec/model_switch.lock")
_LOADING_GRACE_S = 300.0   # a just-started server binds its port only once loaded
_SWITCH_BACK_OKS = 2       # good local probes in a row before switching back
_FALLBACK_ALERT_KEY = "llm_auto_fallback"


@contextlib.contextmanager
def _switch_lock(blocking: bool = True):
    """One model switch at a time across CODEC's processes. Yields True when
    held; with blocking=False, False while another switch holds it."""
    os.makedirs(os.path.dirname(_SWITCH_LOCK_PATH), exist_ok=True)
    fd = os.open(_SWITCH_LOCK_PATH, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            lock_fd(fd, blocking=blocking)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            unlock_fd(fd)
    finally:
        os.close(fd)


def _set_auto_flag(value: Optional[Dict[str, Any]]) -> None:
    cfg = _load_config()
    if value is None:
        if "llm_auto_fallback_active" not in cfg:
            return
        cfg.pop("llm_auto_fallback_active", None)
    else:
        cfg["llm_auto_fallback_active"] = value
    atomic_write_json(config_path(), cfg)


def _fallback_entry(cfg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The cloud entry the owner opted in to, or None (the default: no fallback)."""
    return codec_cloud_models.entry_for_id(cfg.get("llm_auto_fallback"), cfg)


def pm2_app_loading(procs: Any, name: str, now: Optional[float] = None) -> bool:
    """True while PM2 app `name` in a `pm2 jlist` list is online but started
    less than 5 min ago: a just-started server binds its port only once loaded.
    Pure, so the heartbeat can apply it to the list it already holds (P-059);
    a malformed list or entry gives False."""
    now = time.time() if now is None else now
    try:
        for proc in procs or []:
            if isinstance(proc, dict) and proc.get("name") == name:
                env = proc.get("pm2_env") or {}
                started = float(env.get("pm_uptime") or 0) / 1000.0
                return env.get("status") == "online" and now - started < _LOADING_GRACE_S
    except (AttributeError, TypeError, ValueError):
        return False
    return False


def _server_loading(cfg: Dict[str, Any]) -> bool:
    """True while the PM2 model server is online but started less than 5 min
    ago: it binds its port only after the model has loaded."""
    if codec_portable.WINDOWS and _supervisor_kind(cfg) == "windows":
        return False  # no model server of CODEC's own there
    if model_waiting() is not None:
        return False  # it loads nothing until there is room
    pm2 = shutil.which("pm2")
    if not pm2:
        return False
    try:
        out = subprocess.run([pm2, "jlist"], capture_output=True, text=True,
                             timeout=20).stdout
        return pm2_app_loading(json.loads(out), _pm2_process_name(cfg))
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def _fallback_alert(message: str, *, resolved: bool = False) -> None:
    try:
        import codec_alerts
        if resolved:
            codec_alerts.alert_resolved(_FALLBACK_ALERT_KEY, message)
        else:
            codec_alerts.alert_once(_FALLBACK_ALERT_KEY, "warning", message)
    except Exception:
        pass  # an alert must never stop the switch


def ensure_llm_available() -> Optional[str]:
    """Switch to the owner's cloud fallback if the local model server is down.

    Returns what it did, or None when it did nothing: no opt-in, already on a
    cloud model, the local server listening or still loading, the cloud entry
    blocked (cap reached, no key), or another process switching right now.
    """
    cfg = _load_config()
    entry = _fallback_entry(cfg)
    if entry is None or codec_cloud_models.active_entry(cfg) is not None:
        return None
    if pause_live():
        return None   # an image job paused it on purpose: a pause of minutes must not spend money
    if not codec_cloud_models.is_local_url(_base_url(cfg)):
        return None
    host, port = _host_port(cfg)
    if _is_listening(host, port) or _server_loading(cfg):
        return None
    if codec_cloud_models.block_message(entry):
        return None   # stay put: the local error is the honest answer
    with _switch_lock(blocking=False) as held:
        if not held:
            return None
        cfg = _load_config()
        if codec_cloud_models.active_entry(cfg) is not None:
            return None
        local = get_active(cfg)
        r = _set_active_unlocked(entry["id"], verify=True)
        if not (r.get("ok") and r.get("changed")):
            return None
        _set_auto_flag({"from": local, "at": time.time(), "local_oks": 0})
    label = entry.get("label") or entry["id"]
    _fallback_alert(f"CODEC: the local model ({_friendly(local)}) is not answering. "
                    f"Switched to {label} until it is back.")
    return f"switched to {label}"


def maybe_switch_back() -> Optional[str]:
    """After an automatic fallback, go back to the local model once it answers
    two probes in a row. No restart: the server already serves that model."""
    cfg = _load_config()
    flag = cfg.get("llm_auto_fallback_active")
    if not isinstance(flag, dict):
        return None
    cloud = codec_cloud_models.active_entry(cfg)
    restore = cfg.get("llm_local_restore")
    restore = restore if isinstance(restore, dict) else {}
    local = flag.get("from") or restore.get("llm_model") or DEFAULT_MODEL
    ok = False
    if cloud is not None:
        ok, _ = probe(local, timeout=30.0,
                      base_url=(restore.get("llm_base_url") or DEFAULT_BASE_URL).rstrip("/"))
    with _switch_lock(blocking=False) as held:
        if not held:
            return None
        cfg = _load_config()
        flag = cfg.get("llm_auto_fallback_active")
        if not isinstance(flag, dict):
            return None
        cloud = codec_cloud_models.active_entry(cfg)
        if cloud is None:           # left the cloud some other way
            _set_auto_flag(None)
            return None
        oks = int(flag.get("local_oks") or 0) + 1 if ok else 0
        if oks < _SWITCH_BACK_OKS:
            if oks != flag.get("local_oks"):
                flag["local_oks"] = oks
                _set_auto_flag(flag)
            return None
        _leave_cloud(local)
        _set_auto_flag(None)
    _emit_audit(cloud["id"], local, True, "automatic switch back: local model answers again")
    _fallback_alert(f"CODEC: the local model ({_friendly(local)}) answers again. "
                    f"Switched back to it.", resolved=True)
    return f"back on {_friendly(local)}"


def auto_fallback_tick() -> Optional[str]:
    """One background pass (codec-dashboard, every 60 s): fall back, or come back."""
    return ensure_llm_available() or maybe_switch_back()


# ── Pause for a Create-image job (docs/IMAGE-JOB-MEMORY-DESIGN.md, part 2) ───
# The owner approved (11 Dec 2026) that an image job may stop the PM2 model server
# while it runs when memory is short. pause_local_server() is a STOP only; the one
# start is resume_after_pause(), which goes through restart_for_switch(), the
# switch's own path, unchanged. While the marker is live nothing restarts the
# server behind the job's back (codec_alerts), the cloud fallback stays off, and a
# call to the local model gets pause_message() instead of a connection error.

PAUSE_STALE_GRACE_S = 600   # a marker is live for job_timeout_s + this


def pause_path() -> str:
    return os.environ.get("CODEC_MODEL_PAUSE_PATH") or os.path.expanduser("~/.codec/model_paused.json")


def _pid_alive(pid: Any) -> bool:
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        codec_portable.probe(pid)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def read_pause() -> Optional[Dict[str, Any]]:
    """The pause marker as written, or None (absent or unreadable)."""
    try:
        with open(pause_path()) as f:
            marker = json.load(f)
    except (OSError, ValueError):
        return None
    return marker if isinstance(marker, dict) else None


def pause_live(marker: Optional[Dict[str, Any]] = None, now: Optional[float] = None) -> bool:
    """A marker counts only while its owner (the dashboard that wrote it) is alive and
    it is younger than its `until`; a stale marker counts as absent."""
    marker = read_pause() if marker is None else marker
    if not marker:
        return False
    now = time.time() if now is None else now
    try:
        until = float(marker.get("until") or 0)
    except (TypeError, ValueError):
        return False
    return now < until and _pid_alive(marker.get("pid"))


WAIT_FRESH_S = 120   # the launcher writes its file every 30 s; an older one is a leftover


def wait_path() -> str:
    return os.environ.get("CODEC_MODEL_WAIT_PATH") or os.path.expanduser("~/.codec/model_waiting.json")


def model_waiting() -> Optional[Dict[str, Any]]:
    """{"room_gb", "need_gb"} while scripts/start_model_server.sh waits for memory instead of
    loading the model (docs/MEMORY-STUCK-DESIGN.md), else None."""
    try:
        if time.time() - os.path.getmtime(wait_path()) > WAIT_FRESH_S:
            return None
        with open(wait_path()) as f:
            data = json.load(f)
        return {"room_gb": float(data["room_gb"]), "need_gb": float(data["need_gb"])}
    except (OSError, ValueError, TypeError, KeyError):
        return None


def waiting_message() -> Optional[str]:
    waiting = model_waiting()
    if waiting is None:
        return None
    return (f"The local model is not running: it needs {waiting['need_gb']:.0f} GB of memory and this Mac can "
            f"give {waiting['room_gb']:.0f} GB. It starts by itself when there is room. If closing apps does not "
            "help, restart the Mac.")


def pause_message() -> Optional[str]:
    """What a caller of the local model is told while it is paused or waits for memory, or None."""
    marker = read_pause()
    if not pause_live(marker):
        return waiting_message()
    try:
        minutes = max(1, int(marker.get("minutes") or 0))
        about = f" for about {minutes} minute{'s' if minutes != 1 else ''}"
    except (TypeError, ValueError):
        about = ""
    return (f"The local model is paused{about} while an image is made on this Mac. "
            "Try again when the image is done.")


def write_pause(job_id: str, minutes: int, max_s: float, kind: str = "stopped") -> Dict[str, Any]:
    """Write the marker (0600, atomic): owner pid, job id, start time, expected minutes.
    kind "stopped": the PM2 model app was stopped and needs a start afterwards.
    kind "slept": the server kept running with its model unloaded (docs/MODEL-SLEEP-DESIGN.md);
    the marker only keeps local calls from loading it again next to the image job."""
    now = time.time()
    marker = {"pid": os.getpid(), "job": str(job_id), "since": now, "kind": kind,
              "minutes": int(minutes), "until": now + float(max_s) + PAUSE_STALE_GRACE_S}
    os.makedirs(os.path.dirname(pause_path()), exist_ok=True)
    atomic_write_json(pause_path(), marker)
    return marker


def clear_pause() -> None:
    try:
        os.remove(pause_path())
    except OSError:
        pass


SPLASH_BUSY_WAIT_S = 30.0   # as long as /codec/sleep waits
SPLASH_BUSY_RETRY_S = 1.0


def sleep_local_model(cfg: Optional[Dict[str, Any]] = None,
                      timeout: float = 45.0) -> tuple[str, float]:
    """Ask the local model server to unload its model now (POST /codec/sleep, or Splash's
    /v1/memory/release; docs/MODEL-SLEEP-DESIGN.md). The server waits up to 30 s for requests in flight
    and keeps running; the next request loads the model again. Returns (status, seconds):
    "unloaded", "not_loaded" (already asleep), "busy" / "loading" (it did not unload),
    "unsupported" (a server without the sleep: MODEL_IDLE_UNLOAD_MIN off or an older
    launcher), "not_local", "unreachable" or "error". Never raises."""
    c = cfg if cfg is not None else _load_config()
    base, model = local_server_model(c)
    if not codec_cloud_models.is_local_url(base):
        return "not_local", 0.0
    p = urllib.parse.urlparse(base)
    splash = is_splash(model, c)
    path = "/v1/memory/release" if splash else "/codec/sleep"
    req = urllib.request.Request(f"{p.scheme}://{p.netloc}{path}", data=b"{}",
                                 headers={"Content-Type": "application/json"}, method="POST")
    t0 = time.time()
    try:
        while True:
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    status = "unloaded" if splash else json.loads(
                        resp.read(4096).decode("utf-8", "replace")).get("status")
                break
            except urllib.error.HTTPError as e:
                # Splash answers "busy" at once; /codec/sleep waits for requests in flight itself.
                if not (splash and e.code in (409, 503)):
                    raise
                if time.time() - t0 >= SPLASH_BUSY_WAIT_S:
                    return "busy", time.time() - t0
                time.sleep(SPLASH_BUSY_RETRY_S)
    except urllib.error.HTTPError as e:
        return ("unsupported" if e.code in (404, 405) else "error"), time.time() - t0
    except (urllib.error.URLError, OSError):
        return "unreachable", time.time() - t0
    except Exception:
        return "error", time.time() - t0
    known = ("unloaded", "not_loaded", "busy", "loading", "error")
    return (status if status in known else "error"), time.time() - t0


_WARM_LOCK = threading.Lock()


def warm_local_model(cfg: Optional[Dict[str, Any]] = None) -> str:
    """Load the local model ahead of the owner's message (docs/MODEL-SLEEP-DESIGN.md,
    part 3): the chat page calls it when it opens or the message box gets focus, so a
    model that slept loads while he types. Returns "loaded" (already in memory),
    "warming" (a 1-token probe started in a daemon thread, or one is running) or a skip
    reason: "cloud" (chat on a cloud model), "not_local", "image_job" (a Create-image job
    runs: a load next to it overflows memory), "paused". Never raises, never waits."""
    try:
        c = cfg if cfg is not None else _load_config()
        if codec_cloud_models.active_entry(c) is not None:
            return "cloud"
        base, model = local_server_model(c)
        if not codec_cloud_models.is_local_url(base):
            return "not_local"
        if pause_live():
            return "paused"
        import codec_image   # stale locks (dead runner) are ignored there
        if codec_image.busy_message():
            return "image_job"
        if health_model(base) is not None:
            return "loaded"
        if not _WARM_LOCK.acquire(blocking=False):
            return "warming"

        def _run() -> None:
            try:
                probe(model, 300.0, base)
            finally:
                _WARM_LOCK.release()
        try:
            threading.Thread(target=_run, daemon=True, name="model-warm").start()
        except Exception:
            _WARM_LOCK.release()
            raise
        return "warming"
    except Exception:
        return "error"


def local_server_online(cfg: Optional[Dict[str, Any]] = None) -> bool:
    """Is the PM2 model app online? A server that is already off cannot be paused."""
    c = cfg if cfg is not None else _load_config()
    if codec_portable.WINDOWS and _supervisor_kind(c) == "windows":
        return False
    return _pm2_pid(_pm2_process_name(c)) is not None


def pause_local_server(process: Optional[str] = None) -> tuple[bool, str, float]:
    """Stop the PM2 model server for an image job, then wait until PM2 reports it
    offline and its port is free (the check of step 1 of restart_server). Returns
    (ok, detail, seconds). Never starts anything and never raises. PM2 only: on
    launchd (the buyer app) no stop verb is allowed, so it refuses. On Windows CODEC
    runs no model server of its own."""
    cfg = _load_config()
    kind = _supervisor_kind(cfg)
    if kind == "launchd":
        return False, "launchd: the model server is never stopped there", 0.0
    if kind == "windows":
        return False, "windows: CODEC runs no model server of its own there", 0.0
    name = process or _pm2_process_name(cfg)
    host, port = _host_port(cfg)
    pm2 = shutil.which("pm2")
    if not pm2:
        return False, "pm2 not on PATH", 0.0
    t0 = time.time()
    try:
        subprocess.run([pm2, "stop", name], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"stopping {name} failed: {type(e).__name__}", time.time() - t0
    deadline = time.time() + _RESTART_RESPAWN_TIMEOUT
    while True:
        if _pm2_pid(name) is None and not _is_listening(host, port):
            return True, f"{name} stopped", time.time() - t0
        if time.time() >= deadline:
            return False, (f"{name} did not release within {_RESTART_RESPAWN_TIMEOUT:.0f}s "
                           "of the stop"), time.time() - t0
        time.sleep(0.5)


def pause_audit(event: str, ok: bool, message: str, extra: Dict[str, Any]) -> None:
    """model_server_paused / model_server_resumed: figures and reason codes only."""
    try:
        from codec_audit import audit
        audit(event=event, source="codec-models", outcome="ok" if ok else "error",
              level="info" if ok else "warning", message=message, extra=extra)
    except Exception:
        pass


def resume_after_pause(reason: str = "job_end") -> tuple[bool, str, float]:
    """Start the model server again after an image job paused it: restart_for_switch()
    under the switch lock, then delete the marker. Returns (ok, detail, start seconds).

    If chat was switched to a cloud model by hand during the pause, nothing is started
    (the local server stays off, as on any switch to the cloud; switching back starts
    it). A failed start sends one critical alert; with the marker gone the
    codec_alerts down-service restart takes over."""
    marker = read_pause() or {}
    t0 = time.time()
    ok, detail, result = False, "", "failed"
    try:
        with _switch_lock(blocking=True):
            if codec_cloud_models.active_entry(_load_config()) is not None:
                ok, detail, result = True, "chat is on a cloud model: not started", "skipped"
            else:
                try:
                    ok, detail = restart_for_switch()
                except Exception as e:   # never leave the marker behind
                    ok, detail = False, type(e).__name__
                result = "ok" if ok else "failed"
    finally:
        clear_pause()
    start_s = time.time() - t0
    try:
        paused_s: Optional[float] = round(time.time() - float(marker.get("since") or t0), 1)
    except (TypeError, ValueError):
        paused_s = None
    pause_audit("model_server_resumed", result != "failed", f"model server resume: {result}",
                {"result": result, "reason": reason, "paused_s": paused_s,
                 "start_s": round(start_s, 1)})
    if result == "failed":
        try:
            import codec_alerts
            codec_alerts.alert_once(
                "model_pause_resume_failed", "critical",
                "CODEC ALERT: the local model did not come back after an image job paused it. "
                "The service check will try to restart it.")
        except Exception:
            pass
    return ok, detail, start_s


def recover_pause_at_start() -> Optional[str]:
    """Dashboard start: a marker whose owner is no longer alive (the dashboard died
    mid-pause) gets one restart_for_switch() under the switch lock, then is deleted."""
    marker = read_pause()
    if marker is None or _pid_alive(marker.get("pid")):
        return None
    if marker.get("kind") == "slept":       # the server never stopped: nothing to start
        clear_pause()
        return "model sleep marker cleared"
    ok, detail, _s = resume_after_pause("startup_recovery")
    return f"model pause recovered: {'ok' if ok else 'failed'} ({detail})"


def start_pause_recovery() -> None:
    """codec-dashboard's start: recover_pause_at_start() in a daemon thread (a restart can
    take minutes). Does nothing without a marker or while its owner is alive. Never raises."""
    try:
        import threading
        threading.Thread(target=recover_pause_at_start, daemon=True,
                         name="model-pause-recovery").start()
    except Exception:
        pass
