"""First-run connection setup: give CODEC a brain.

WHY THIS EXISTS (2026-09-04)
---------------------------
A fresh paid install could not talk to any model at all. `fetch_models.py`
downloads Qwen2.5-7B-Instruct-4bit; the chat handler defaulted to
Qwen3.6-35B-A3B-4bit, which was never downloaded; the installer wrote neither
`llm_model` nor `llm_base_url`. So the first message a buyer sent failed, and
there was no UI anywhere to fix it. Nobody noticed because the developer's
machine has every model and a hand-tuned config.

THE CONTRACT
------------
Three ways to connect, all ending in the same place — `llm_base_url` +
`llm_model` in config.json, with any secret in the Keychain:

  local  : an MLX model served by the bundled mlx_vlm server on :8083.
  ava    : AVA Digital's proxy, authorised by the buyer's own licence key.
           No API key to find — this is the zero-friction path.
  custom : ANY OpenAI-compatible endpoint (Ollama, LM Studio, OpenRouter,
           Together, a self-hosted vLLM). One base URL + one optional key,
           because enumerating providers is a treadmill and this covers them
           all through the same `/chat/completions` shape codec_llm already
           speaks.

`verify()` is the load-bearing part. Setting a provider proves nothing; the
screen only clears once a real request has come back from a real endpoint. A
setup flow that says "connected" without asking the model anything is how the
current install shipped broken.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional

import codec_models
import codec_portable
from codec_jsonstore import atomic_write_json

from codec_config_path import config_path  # where config.json is (CODEC_CONFIG_PATH in tests)
MODELS_DIR = os.path.expanduser("~/.codec/models")
HF_CACHE = os.path.expanduser("~/.cache/huggingface/hub")

# The model fetch_models.py actually downloads for a fresh install. The old
# default named a 20 GB model nobody had — the mismatch that made every first
# chat fail. Keep these two in step: packaging/macos/models.json is the source.
# The id itself is codec_models.DEFAULT_MODEL (P-057: one place for model ids).
BUNDLED_LOCAL_MODEL = codec_models.DEFAULT_MODEL


def bundled_local_revision():
    """The commit the model download is pinned to, read from models.json (a branch name can
    change under us). In the repo that is packaging/macos/models.json; in the app it is
    Resources/models.json, next to Resources/app. CODEC_MODELS_JSON overrides both.
    Returns None when no manifest lists the model, and the download then follows the default branch."""
    here = os.path.dirname(os.path.abspath(__file__))
    for path in (os.environ.get("CODEC_MODELS_JSON", ""),
                 os.path.join(here, "packaging", "macos", "models.json"),
                 os.path.join(os.path.dirname(here), "models.json")):
        try:
            with open(path, encoding="utf-8") as f:
                models = json.load(f)["models"]
        except (OSError, ValueError, KeyError):
            continue
        for m in models:
            if m.get("repo") == BUNDLED_LOCAL_MODEL and re.fullmatch(r"[0-9a-f]{40}", str(m.get("revision", ""))):
                return m["revision"]
    return None
# Windows tries ::1 for "localhost" first and loses two seconds a request: llama-server listens on one address.
LOCAL_BASE_URL = "http://127.0.0.1:8083/v1" if codec_portable.WINDOWS else "http://localhost:8083/v1"

AVA_PROXY_URL = "https://ava-proxy.lucyvpa.com"
AVA_DEFAULT_MODEL = "gemini-2.5-flash-lite"

PROVIDERS = ("local", "ava", "custom")

# The bearer for llm_base_url lives in ONE Keychain slot: "llm_api_key", which
# is what codec_dashboard already reads via codec_config.get_llm_api_key().
# The first version stored custom keys under a separate slot; verify() added
# the key itself and went green, then every real chat sent no key and got 401.
# A false green from the setup screen is the exact failure it exists to prevent,
# so setup and chat now read the same slot by construction.
KEY_SLOT = "llm_api_key"

_USE_INSTEAD = " Use your own model address or Ollama."


def _load_config() -> Dict[str, Any]:
    try:
        with open(config_path()) as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}


def _save_config(cfg: Dict[str, Any]) -> None:
    atomic_write_json(config_path(), cfg)


# ── What is on this machine ──────────────────────────────────────────────────

def _dir_has_weights(path: str, min_bytes: int = 500 * 1024 * 1024) -> bool:
    """True when a directory holds real weights, not a metadata stub.

    A HF cache entry exists as soon as anything is fetched, including a few KB
    of metadata, so presence of the directory means nothing.
    """
    total = 0
    for root, _dirs, files in os.walk(path):
        for fn in files:
            if fn.endswith((".safetensors", ".gguf", ".bin")):
                try:
                    total += os.path.getsize(os.path.join(root, fn))
                except OSError:
                    pass
            if total >= min_bytes:
                return True
    return False


def discover_local_models() -> List[Dict[str, Any]]:
    """Chat-capable local models with real weights, from both model roots."""
    if codec_portable.WINDOWS:                       # its server reads one kind of model, the one CODEC brings
        import codec_win_llm
        return [] if codec_win_llm.missing() else [{"id": codec_win_llm.MODEL_ID, "source": "codec"}]
    found: List[Dict[str, Any]] = []
    seen: set[str] = set()

    for entry in sorted(os.listdir(HF_CACHE)) if os.path.isdir(HF_CACHE) else []:
        if not entry.startswith("models--"):
            continue
        model_id = entry[len("models--"):].replace("--", "/")
        low = model_id.lower()
        if any(t in low for t in ("whisper", "kokoro", "embed", "clip", "rerank", "bge")):
            continue
        path = os.path.join(HF_CACHE, entry)
        if not _dir_has_weights(path):
            continue
        if model_id not in seen:
            seen.add(model_id)
            found.append({"id": model_id, "source": "hf_cache"})

    if os.path.isdir(MODELS_DIR):
        for entry in sorted(os.listdir(MODELS_DIR)):
            path = os.path.join(MODELS_DIR, entry)
            if os.path.isdir(path) and _dir_has_weights(path) and entry not in seen:
                seen.add(entry)
                found.append({"id": path, "source": "codec_models_dir"})
    return found


# ── Reading and writing the choice ───────────────────────────────────────────

def get_provider(cfg: Optional[Dict[str, Any]] = None) -> str:
    c = cfg if cfg is not None else _load_config()
    p = c.get("llm_provider_mode")
    return p if p in PROVIDERS else ""


def set_provider(mode: str, *, model: str = "", base_url: str = "",
                 api_key: str = "") -> Dict[str, Any]:
    """Record a provider choice. Does NOT mark it connected — verify() does."""
    if mode not in PROVIDERS:
        return {"ok": False, "error": f"unknown provider: {mode}"}
    if mode == "local" and codec_portable.WINDOWS:
        import codec_win_llm
        model = codec_win_llm.MODEL_ID
        if why := _windows_local_problem():
            return {"ok": False, "error": why + _USE_INSTEAD}

    try:
        with open(config_path()) as f:
            cfg = json.load(f)
    except FileNotFoundError:
        cfg = {}
    except (OSError, ValueError):   # saving over a damaged file would lose the login and every other setting
        from codec_config import _UNREADABLE_MESSAGE
        return {"ok": False, "error": _UNREADABLE_MESSAGE}
    from codec_cloud_models import _norm
    old_url, key = _norm(cfg.get("llm_base_url")), ""
    cfg["llm_provider_mode"] = mode

    if mode == "local":
        chosen = model or BUNDLED_LOCAL_MODEL
        cfg["llm_base_url"] = LOCAL_BASE_URL
        cfg["llm_model"] = chosen
        cfg["llm_provider"] = "mlx"
        # The local server needs no bearer; a stale cloud key must not be sent
        # to it, and the model server must actually be serving THIS model —
        # codec_models.restart_server() makes the launcher preload it.
        _store_key("")
    elif mode == "ava":
        ava = cfg.get("ava") if isinstance(cfg.get("ava"), dict) else {}
        cfg["llm_base_url"] = (ava.get("proxy_url") or AVA_PROXY_URL).rstrip("/") + "/v1"
        cfg["llm_model"] = model or ava.get("default_cloud_model") or AVA_DEFAULT_MODEL
        cfg["llm_provider"] = "ava"
        # The proxy is authorised by the licence key, so THAT is the bearer the
        # chat path must send. Put it where the chat path looks. The key itself is
        # in the Keychain (R-03); one still in this file moves there now and the
        # field is blanked in `cfg` too, so the save below does not write it back.
        key = _license_key(cfg)
    else:  # custom
        base_url, api_key = base_url.strip(), api_key.strip()
        if not base_url:
            return {"ok": False, "error": "a base URL is required"}
        if not (api_key.isascii() and api_key.isprintable()):   # the HTTP library would log it with its error
            return {"ok": False, "error": _BAD_KEY}
        key = api_key
        cfg["llm_base_url"] = base_url.rstrip("/")
        cfg["llm_model"] = model.strip()
        cfg["llm_provider"] = "custom"
    # A key and the address it belongs to never part: the old key (another provider's, or the AVA licence key) goes
    # before the new address is saved, and the new one is stored after it.
    if mode != "local" and _norm(cfg["llm_base_url"]) != old_url and _store_key(""):
        return {"ok": False, "error": _KEY_NOT_REMOVED_WINDOWS if codec_portable.WINDOWS else _KEY_NOT_REMOVED}
    # Never on disk, whatever an older build left behind.
    cfg.pop("llm_api_key", None)

    # A new choice is unproven until verify() says otherwise.
    cfg["llm_verified_at"] = ""
    _save_config(cfg)
    if (key or mode == "ava") and (err := _store_key(key)):
        return {"ok": False, "error": err}
    if mode == "local":
        try:
            import codec_models
            if codec_portable.WINDOWS:      # verify() waits for it
                threading.Thread(target=codec_models.restart_for_switch, daemon=True).start()
            else:
                codec_models.restart_server()   # preload the chosen model; best effort
        except Exception:
            pass
    return {"ok": True, "provider": mode,
            "model": cfg.get("llm_model", ""), "base_url": cfg.get("llm_base_url", "")}


def _license_key(cfg: Dict[str, Any]) -> str:
    """The licence key: Keychain, or ava.license_key in this file, moved to the
    Keychain on first read (codec_config.get_license_key, R-03)."""
    import codec_config
    return codec_config.get_license_key(cfg, config_path())


_BAD_KEY = ("The API key holds a character that cannot be sent, such as a line break or a curly quote. "
            "Copy the key again and enter only the key.")
_KEY_NOT_REMOVED = ("The key of the old address could not be removed from the macOS Keychain, so nothing was "
                    "changed. Unlock this Mac and try again.")
_KEY_NOT_REMOVED_WINDOWS = ("The key of the old address could not be removed from the protected storage of Windows, "
                            "so nothing was changed. Sign out of Windows, sign in again and try once more.")


def _store_key(key: str) -> str:
    """Keychain only, in the slot the chat path reads. config.json is backed up
    and pasted into support threads. Returns "" or why the key was not saved."""
    try:
        from codec_keychain import keychain_set
        saved = keychain_set(KEY_SLOT, key)
    except Exception:
        saved = False
    # codec_config caches secrets for 30s; a chat sent right after setup must
    # not read a stale empty value.
    try:
        import codec_config
        cache = getattr(codec_config, "_SECRET_CACHE", None)
        if isinstance(cache, dict):
            cache.pop(KEY_SLOT, None)
        # A plain-text key an old config.json held at start would answer for an emptied slot.
        if saved and codec_config.cfg.get(KEY_SLOT):
            codec_config.cfg[KEY_SLOT] = ""
    except Exception:
        pass
    if saved:
        return ""
    if codec_portable.WINDOWS:
        return ("The key could not be saved in the protected storage of Windows. "
                "Sign out of Windows, sign in again and try once more.")
    return "The key could not be saved in the macOS Keychain. Unlock this Mac and try again."


def get_key() -> str:
    """Read the SAME slot the chat path reads — so verify() proves what chat
    will actually send, not what setup happens to remember."""
    try:
        from codec_keychain import keychain_get
        return keychain_get(KEY_SLOT) or ""
    except Exception:
        return ""


# ── Proving it works ─────────────────────────────────────────────────────────

def verify(timeout: float = 45.0) -> Dict[str, Any]:
    """Ask the configured endpoint a real question.

    Returns {ok, detail, model, base_url}. On success, stamps
    `llm_verified_at` — the only thing that clears the first-run screen.

    Every failure reports WHY in the user's terms. "Something went wrong" is
    what made the original breakage take a day to find.
    """
    cfg = _load_config()
    base_url = cfg.get("llm_base_url", "")
    model = cfg.get("llm_model", "")
    mode = get_provider(cfg)

    if not mode:
        return {"ok": False, "detail": "No provider chosen yet."}
    if not base_url:
        return {"ok": False, "detail": "No base URL configured."}
    if not model:
        return {"ok": False, "detail": "No model name configured."}
    if mode == "local" and codec_portable.WINDOWS:
        import codec_win_llm
        if why := _windows_local_problem():
            return {"ok": False, "detail": why + _USE_INSTEAD}
        if not codec_win_llm.start():
            return {"ok": False, "model": model, "base_url": base_url,
                    "detail": "The model of this PC did not start. Close programs that use much memory and try again."}

    if mode == "local" and not codec_portable.WINDOWS:
        local = {m["id"] for m in discover_local_models()}
        if model not in local:
            return {"ok": False, "model": model, "base_url": base_url,
                    "detail": (f"{model} is not downloaded on this Mac. "
                               f"Download it, or pick one of: "
                               f"{', '.join(sorted(local)) or 'none found'}.")}
    elif mode != "local":
        # Read the key exactly as chat will: from the shared slot, never from a
        # private copy — otherwise verify() can pass while chat fails.
        key = get_key()
        if mode == "ava" and not key:
            return {"ok": False, "detail": "No licence key — AVA cloud needs the key from your welcome email."}
        t0 = time.time()
        reply, why = _ask_as_chat(cfg, base_url, model, key, timeout)
        if why:
            return {"ok": False, "model": model, "base_url": base_url,
                    "detail": _explain(why, mode, base_url, model, bool(key), timeout)}
        return _connected(base_url, model, reply, t0)

    body = json.dumps({"model": model,
                       "messages": [{"role": "user", "content": "Reply with the single word: READY"}],
                       "max_tokens": 8, "temperature": 0}).encode()
    headers = {"Content-Type": "application/json"}

    req = urllib.request.Request(base_url.rstrip("/") + "/chat/completions",
                                 data=body, headers=headers)
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8", "replace")[:300]
        except Exception:
            pass
        return {"ok": False, "model": model, "base_url": base_url,
                "detail": _explain_http(e.code, detail, mode)}
    except urllib.error.URLError as e:
        return {"ok": False, "model": model, "base_url": base_url,
                "detail": f"Could not reach {base_url} ({e.reason}). Is CODEC's model server running?"}
    except Exception as e:
        return {"ok": False, "model": model, "base_url": base_url,
                "detail": f"{type(e).__name__}: {e}"}

    try:
        reply = payload["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        return {"ok": False, "model": model, "base_url": base_url, "detail": _NOT_CHAT_FORMAT}
    return _connected(base_url, model, reply or "", t0)


_NOT_CHAT_FORMAT = ("The endpoint answered, but not in OpenAI chat format. "
                    "Check the base URL ends at /v1.")


def _connected(base_url: str, model: str, reply: str, t0: float) -> Dict[str, Any]:
    """Stamp the connection that answered. The page can save another one while the test runs."""
    import codec_config

    def _stamp(c: Dict[str, Any]) -> bool:
        same = c.get("llm_base_url") == base_url and c.get("llm_model") == model
        if same:
            c["llm_verified_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        return same

    try:
        same = codec_config.update_config(_stamp, path=config_path())
    except codec_config.ConfigUnreadable as e:
        return {"ok": False, "model": model, "base_url": base_url, "detail": str(e)}
    if not same:
        return {"ok": False, "model": model, "base_url": base_url,
                "detail": "The connection was changed while it was being tested. Test it again."}
    return {"ok": True, "model": model, "base_url": base_url,
            "detail": f"Answered in {time.time() - t0:.1f}s",
            "reply": reply.strip()[:80]}


def _ask_as_chat(cfg: Dict[str, Any], base_url: str, model: str, key: str,
                 timeout: float) -> tuple[str, Dict[str, Any]]:
    """(the first words of the reply, why there is none) from one question sent through the function
    chat streams with, with the fields every chat sends: green here means chat works too."""
    import codec_llm
    import codec_vibe_chat
    fields = codec_vibe_chat._llm_kwargs(
        codec_vibe_chat.Llm("local", base_url, model, "", api_key=key), cfg)
    fields["timeout"] = timeout
    why: Dict[str, Any] = {}
    reply, thinks = "", False
    items = codec_llm.stream([{"role": "user", "content": "Reply with the single word: READY"}],
                             **fields, keepalive=True, error_sentinel=True,
                             inline_reasoning=True, usage_sentinel=True, error_out=why)
    for item in items:
        if not isinstance(item, str):
            continue
        thinks = thinks or item == "<think>"
        reply += item
        if thinks or len(reply) > 80:
            break       # it streams: the rest of the reply (or minutes of thinking) proves nothing more
    items.close()
    reply = "" if thinks else codec_llm.strip_think(reply)
    if not why and not reply and not thinks:
        why["empty"] = True
    return reply, why


def _said(text: str) -> str:
    """The provider's own words out of an error body: one short line, "" for a web page."""
    try:
        d = json.loads(text)
        d = d[0] if isinstance(d, list) and d else d
        e = (d.get("error") or d.get("detail") or d.get("message")) if isinstance(d, dict) else ""
        e = e.get("message") if isinstance(e, dict) else e
        text = e if isinstance(e, str) and e else text
    except ValueError:
        pass
    return "" if text.lstrip().startswith("<") else " ".join(text.split())[:160]


_UNKNOWN_MODEL = re.compile(r"model[ _]not[ _]found|not a valid model|unknown model|no such model|"
                            r"\bmodel\b.{0,120}?(?:not found|not exist|not offered)", re.I | re.S)


def _explain(why: Dict[str, Any], mode: str, base_url: str, model: str, has_key: bool,
             timeout: float) -> str:
    """Why an address of the owner's own (or AVA's proxy) gave no reply: what happened, what to do."""
    import requests
    if "blocked" in why:
        return why["blocked"]
    try:
        url = urllib.parse.urlparse(base_url)
        on_this_computer = url.hostname in ("localhost", "127.0.0.1", "::1")
        ollama = on_this_computer and url.port == 11434
    except ValueError:
        return _BAD_ADDRESS

    if "status" in why:
        code, said = why["status"], _said(why["text"])
        if code in (401, 403) and mode == "custom" and not has_key:
            return f"This address wants an API key ({code}). Enter the key and try again."
        if code in (400, 404, 422) and _UNKNOWN_MODEL.search(why["text"]):
            if ollama:
                return (f'Ollama does not have the model "{model}" yet. Run "ollama pull {model}" first, '
                        "then try again.")
            return (f'The address does not know the model "{model}" ({code}). Check the exact model name '
                    "in your provider's list.")
        if code == 404 and "/v1" not in url.path:
            return (f"There is no chat at {base_url} (404). The address usually ends in /v1: "
                    f"try {base_url.rstrip('/')}/v1.")
        if code in (400, 402, 422):
            return (f"The address refused the test question ({code}). "
                    + (f"It said: {said}" if said else "Check the address and the model name."))
        return _explain_http(code, said, mode)

    e = why.get("exception")
    if e is None:
        return _NOT_CHAT_FORMAT
    if isinstance(e, (requests.exceptions.MissingSchema, requests.exceptions.InvalidSchema,
                      requests.exceptions.InvalidURL)):
        return _BAD_ADDRESS
    if isinstance(e, (requests.exceptions.InvalidHeader, UnicodeError)):
        return _BAD_KEY
    if isinstance(e, (TimeoutError, requests.exceptions.Timeout)) or "timed out" in str(e):
        if on_this_computer:
            return (f"The model did not answer within {timeout:.0f} seconds. The first answer can take longer "
                    "while the model loads. Try again.")
        return (f"{base_url} did not answer within {timeout:.0f} seconds. Check the address and your "
                "internet connection, then try again.")
    if isinstance(e, requests.exceptions.ConnectionError):
        if ollama:
            return "Ollama is not running on this computer. Start it, then try again."
        if on_this_computer:
            return f"Could not reach {base_url}. Start the program that serves the model, then try again."
        return f"Could not reach {base_url}. Check the address and your internet connection."
    return f"The test stopped before the model answered ({type(e).__name__}). Try again."


_BAD_ADDRESS = "The address is not complete. It must start with https:// or http:// and usually ends in /v1."


def _explain_http(code: int, detail: str, mode: str) -> str:
    if code in (401, 403):
        if mode == "ava":
            return "Your licence key was rejected. Check it is the key from your welcome email."
        return "The API key was rejected (401). Check the key and that it matches this endpoint."
    if code == 404:
        return f"The endpoint returned 404 — the model name may be wrong, or the URL should end at /v1. ({detail[:120]})"
    if code == 429:
        return "Rate-limited by the provider (429). Wait a moment and try again."
    if 500 <= code < 600:
        return f"The provider returned a server error ({code}). {detail[:120]}"
    return f"HTTP {code}: {detail[:160]}"


def _local_server_listening(timeout: float = 1.0) -> bool:
    import socket
    from urllib.parse import urlparse
    u = urlparse(LOCAL_BASE_URL)
    try:
        with socket.create_connection((u.hostname or "localhost", u.port or 8083), timeout=timeout):
            return True
    except OSError:
        return False


def status() -> Dict[str, Any]:
    """What the first-run screen asks: is there a working brain?"""
    cfg = _load_config()
    mode = get_provider(cfg)
    windows = codec_portable.WINDOWS
    # The connect screen puts " Choose AVA cloud or your own endpoint." after the reason.
    if windows:                                      # its server starts when the model is chosen
        import codec_win_llm
        reason = codec_win_llm.cannot()
        local_up, more = not reason, {"local_note": codec_win_llm.SLOW, "download_bytes": codec_win_llm.size()}
    else:
        local_up, reason, more = _local_server_listening(), "CODEC's local model server is not running on this Mac.", {}
    return {
        **more,
        # A buyer's build cannot serve a local model unless the model server
        # is part of the fleet AND running. Say so instead of offering an option
        # that fails after a 4 GB download.
        "local_available": local_up,
        "local_reason": "" if local_up else reason,
        "connected": bool(mode and cfg.get("llm_verified_at")) and not (windows and mode == "local" and _windows_local_problem()),
        "provider": mode,
        "model": cfg.get("llm_model", ""),
        "base_url": cfg.get("llm_base_url", ""),
        "verified_at": cfg.get("llm_verified_at", ""),
        "local_models": discover_local_models(),
        "bundled_model": BUNDLED_LOCAL_MODEL,
        "has_license": bool(_license_key(cfg)),
    }


# ── Downloading the bundled model from the connect screen ────────────────────
#
# first_run.py invoked fetch_models WITHOUT --yes, so the "bundled" LLM was a
# dry run — a fresh install never had it. Downloading 4 GB behind a first-run
# script with no UI was the wrong place anyway: the user should choose it, see
# it progress, and be able to pick the cloud instead. So it lives here, behind
# a button, with a byte count the screen can poll.

BUNDLED_APPROX_BYTES = int(4.3 * 1024 ** 3)
_DL_LOCK = threading.Lock()
_DL: Dict[str, Any] = {"state": "idle", "bytes": 0, "error": "", "dest": "", "started": 0.0}


def _dir_bytes(path: str) -> int:
    total = 0
    for root, _d, files in os.walk(path):
        for fn in files:
            try:
                total += os.path.getsize(os.path.join(root, fn))
            except OSError:
                pass
    return total


def _download_bytes() -> int:
    if codec_portable.WINDOWS:
        import codec_win_llm
        return codec_win_llm.size()
    return BUNDLED_APPROX_BYTES


def _windows_local_problem() -> str:
    """Why the model of this PC cannot be used, or ""."""
    import codec_win_llm
    return codec_win_llm.cannot() or ("The model for this PC is not downloaded yet." if codec_win_llm.missing() else "")


def _bundled_dest() -> str:
    if codec_portable.WINDOWS:
        import codec_win_llm
        return codec_win_llm.FOLDER
    return os.path.join(MODELS_DIR, BUNDLED_LOCAL_MODEL.split("/")[-1])


def download_status() -> Dict[str, Any]:
    with _DL_LOCK:
        st = dict(_DL)
    if st["state"] == "running" and st["dest"]:
        st["bytes"] = _dir_bytes(st["dest"])
    st["approx_bytes"] = _download_bytes()
    st["percent"] = min(99, int(100 * st["bytes"] / st["approx_bytes"])) if st["state"] == "running" else (100 if st["state"] == "done" else 0)
    return st


def start_download(fetch=None) -> Dict[str, Any]:
    """Begin downloading the bundled LLM into ~/.codec/models in a thread.

    `fetch` is injectable so tests never touch the network. Refuses to start a
    second download while one runs, and refuses if the weights already exist.
    """
    if codec_portable.WINDOWS:
        import codec_win_llm
        if why := codec_win_llm.cannot():
            return {"ok": False, "error": why + _USE_INSTEAD}
    dest = _bundled_dest()
    # Order matters: a download in flight has already written real bytes, so
    # the weights check would call a half-finished download "already
    # downloaded" and a second click would be refused for the wrong reason.
    with _DL_LOCK:
        if _DL["state"] == "running":
            return {"ok": False, "error": "a download is already running"}
        if not codec_win_llm.missing() if codec_portable.WINDOWS else _dir_has_weights(dest):
            return {"ok": False, "error": "already downloaded", "dest": dest}
        _DL.update(state="running", bytes=0, error="", dest=dest, started=time.time())

    def _work():
        try:
            os.makedirs(dest, exist_ok=True)
            if fetch is not None:
                fetch(BUNDLED_LOCAL_MODEL, dest)
            elif codec_portable.WINDOWS:
                codec_win_llm.fetch()
            else:
                from huggingface_hub import snapshot_download
                snapshot_download(repo_id=BUNDLED_LOCAL_MODEL, revision=bundled_local_revision(), local_dir=dest)
            if not (discover_local_models() if codec_portable.WINDOWS else _dir_has_weights(dest)):
                raise RuntimeError("download finished but no weights were written")
            with _DL_LOCK:
                _DL.update(state="done", bytes=_dir_bytes(dest))
        except Exception as e:  # report, never hang the screen
            with _DL_LOCK:
                _DL.update(state="error", error=f"{type(e).__name__}: {e}"[:300])

    threading.Thread(target=_work, daemon=True, name="codec-model-download").start()
    return {"ok": True, "dest": dest, "approx_bytes": _download_bytes()}
