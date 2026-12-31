"""CODEC config API — Settings UI backing.

F1 / SR-50: extracted from codec_dashboard.py. The 22-rule validation
matrix + sensitive-field masking helpers move with the GET/PUT endpoints
so the whole config-surface lives in one place.

  - GET /api/config  returns grouped sections with sensitive fields masked
  - PUT /api/config  validates per-rule + merges, skipping masked values

UI phase 2 P2.10 (docs/P2.10-DESIGN.md): the Settings page also edits the
nested blocks (shift_report, observer, daybreak, ask_user, step_budget, image,
ui_prefs). PUT merges those into their block instead of flattening them, with
their own rules. /api/config/raw is the Advanced editor: the whole file,
secrets masked; a save merges and never deletes a key.
"""
from __future__ import annotations

import asyncio
import json
from urllib.parse import urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

import codec_hotkeys
import codec_portable
import codec_words
from codec_config_path import config_path  # where config.json is (CODEC_CONFIG_PATH in tests)

router = APIRouter()


def _mask_sensitive(value: str) -> str:
    """Mask sensitive field values, showing only last 4 characters."""
    if not value or not isinstance(value, str):
        return ""
    if len(value) <= 4:
        return "****"
    return "*" * (len(value) - 4) + value[-4:]


# Fields that contain secrets and must be masked in GET responses
_SENSITIVE_FIELDS = {"llm_api_key", "dashboard_token", "auth_pin_hash"}


def _hide(value, name: str = ""):
    """`value` for the Advanced editor: every text whose setting is named like a secret, at any depth, masked."""
    if isinstance(value, dict):
        return {k: _hide(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [_hide(v, name) for v in value]
    secret = isinstance(value, str) and (name in _SENSITIVE_FIELDS or _secret_name(name))
    return _mask_sensitive(value) if secret else value


def _secret_name(name) -> bool:
    from codec_doctor import _NOT_SECRET_NAME, _SECRET_NAME
    name = str(name)
    return name == "license_key" or bool(_SECRET_NAME.search(name) and not _NOT_SECRET_NAME.search(name))


def _unhide(edited, saved, name: str = ""):
    """What the editor sent back, with each secret it left masked as it is saved."""
    if isinstance(edited, dict) and isinstance(saved, dict):
        return {k: _unhide(v, saved.get(k), k) for k, v in edited.items()}
    if isinstance(edited, list) and isinstance(saved, list) and len(edited) == len(saved):
        return [_unhide(e, s, name) for e, s in zip(edited, saved)]
    return saved if edited == _hide(saved, name) else edited

# Validation rules: field -> (type, required, extra_checks)
# extra_checks is a callable returning (ok, error_msg)
_VALIDATION_RULES = {
    "agent_name":          (str,  True,  lambda v: (len(v.strip()) > 0, "agent_name cannot be empty")),
    "llm_provider":        (str,  True,  lambda v: (len(v.strip()) > 0, "llm_provider cannot be empty")),
    "llm_model":           (str,  False, None),
    "llm_base_url":        (str,  False, lambda v: (v == "" or v.startswith("http"), "llm_base_url must be a valid URL")),
    "llm_api_key":         (str,  False, None),
    "streaming":           (bool, False, None),
    "vision_base_url":     (str,  False, lambda v: (v == "" or v.startswith("http"), "vision_base_url must be a valid URL")),
    "vision_model":        (str,  False, None),
    "tts_engine":          (str,  False, None),
    "tts_url":             (str,  False, lambda v: (v == "" or v.startswith("http"), "tts_url must be a valid URL")),
    "tts_model":           (str,  False, None),
    "tts_voice":           (str,  False, None),
    "tts_speed":           ((int, float), False, lambda v: (0.5 <= v <= 2.0, "tts_speed must be between 0.5 and 2.0")),
    "stt_engine":          (str,  False, None),
    "stt_url":             (str,  False, lambda v: (v == "" or v.startswith("http"), "stt_url must be a valid URL")),
    # P-029: codec.py listens for these, so only keys it can hear (F1 to F20, not Dictate's F5).
    "key_toggle":          (str,  True,  lambda v: (codec_hotkeys.field_problem("key_toggle", v) is None,
                                                    codec_hotkeys.field_problem("key_toggle", v))),
    "key_voice":           (str,  True,  lambda v: (codec_hotkeys.field_problem("key_voice", v) is None,
                                                    codec_hotkeys.field_problem("key_voice", v))),
    "key_text":            (str,  True,  lambda v: (codec_hotkeys.field_problem("key_text", v) is None,
                                                    codec_hotkeys.field_problem("key_text", v))),
    "wake_word_enabled":   (bool, False, None),
    "wake_phrases":        (list, False, None),
    "wake_energy":         ((int, float), False, lambda v: (v >= 0, "wake_energy cannot be negative")),
    "auth_enabled":        (bool, False, None),
    "auth_session_hours":  ((int, float), False, lambda v: (v > 0, "auth_session_hours must be positive")),
    "auth_passkey_login":  (bool, False, None),
    "dashboard_token":     (str,  False, None),
}


def _in(*allowed):
    return lambda v: (v in allowed, "must be one of " + ", ".join(str(a) for a in allowed))


def _between(lo, hi):
    return lambda v: (lo <= v <= hi, f"must be between {lo} and {hi}")


_NUM = (int, float)
_OPT_STR = (str, type(None))

# P2.10: nested blocks the Settings page edits. block -> {field: (type, check, default)}.
# The defaults mirror the modules that read them (skills/shift_report.py,
# codec_observer.py, codec_daybreak.py, codec_ask_user.py, codec_chat_pipeline.py,
# codec_image.py); GET fills them in for fields the file does not have yet.
NESTED_BLOCKS = {
    "shift_report": {
        "enabled": (bool, None, True),
        "daily_at_hour": (int, _between(0, 23), 18),
        "daily_at_minute": (int, _between(0, 59), 0),
        "idle_minutes": (int, _between(5, 240), 30),
        "lookback_hours": (int, _between(1, 72), 24),
        "auto_save_path": (_OPT_STR, None, None),
    },
    "observer": {
        "enabled": (bool, None, True),
        "ocr_enabled": (bool, None, True),
        # AGENTS.md §10: never below 30 s (OCR cost).
        "cadence_active_s": (int, _between(30, 600), 60),
        "cadence_idle_s": (int, _between(60, 1800), 300),
    },
    "daybreak": {
        "include_calendar": (bool, None, True),
        "include_email": (bool, None, True),
        "include_weather": (bool, None, True),
        "include_reminders": (bool, None, True),
        "time_budget_seconds": (_NUM, _between(2, 30), 8),
    },
    "ask_user": {
        "timeout_seconds": (int, _between(30, 3600), 600),
    },
    "step_budget": {
        # AGENTS.md §10: "tune up before tuning out" — 5 (default), 8 or 10.
        "chat": (int, _in(5, 8, 10), 5),
        "voice": (int, _in(5, 8, 10), 5),
    },
    "image": {
        "steps": (int, _between(4, 50), 20),
        "max_count": (int, _between(1, 4), 4),
        "min_free_gb": (_NUM, _between(8, 128), 22),
    },
    "ui_prefs": {},  # the Page Customization switches: any id -> bool
    "chat_context": {},  # how much of a chat each model gets: model id -> tokens or "auto"
    "chat_compact": {
        "enabled": (bool, None, True),
        "at_percent": (int, _between(60, 90), 80),
    },
}


def _vibe_agent_rules() -> dict:
    """P-065 (docs/VIBE-RUNCARD-DESIGN.md): Settings > Vibe. The five limits inside codec_vibe_agent.BOUNDS, two
    switches and the owner's own prompt text, with the agent's own defaults (one source for both)."""
    import codec_vibe_agent as va
    rules = {k: (int, _between(*va.BOUNDS[k]), va.DEFAULTS[k]) for k in va.LIMITS}
    rules["enabled"] = (bool, None, va.DEFAULTS["enabled"])
    rules["allow_commands"] = (bool, None, va.DEFAULTS["allow_commands"])
    rules["append_prompt"] = (str, lambda v: (len(v) <= va.MAX_APPEND_PROMPT,
                                              f"must be at most {va.MAX_APPEND_PROMPT} characters"), "")
    # docs/VIBE-AGENT-NATIVE-TOOLS-DESIGN.md: tools as native schemas (auto = the local model only)
    rules["native_tools"] = (str, _in(*va.NATIVE_MODES), va.DEFAULTS["native_tools"])
    return rules


NESTED_BLOCKS["vibe_agent"] = _vibe_agent_rules()

# Keys the Advanced editor never changes: masked secrets, and the model switch's
# own record of the local model to go back to (AGENTS.md §10).
_RAW_READ_ONLY = _SENSITIVE_FIELDS | {"llm_local_restore"}

# P-005: login keys. auth_pin_hash is never set through the config routes
# (routes/auth.py rehashes it by its own path); the others can be changed
# only from this Mac, so a stolen session cookie used through the tunnel
# cannot turn off the login, stretch it or replace the dashboard token.
_NEVER_PUT_KEYS = {"auth_pin_hash"}
_MAC_ONLY_KEYS = {"auth_enabled", "auth_session_hours", "auth_passkey_login", "dashboard_token"}


def _login_key_refusal(request, changes: dict, current: dict):
    """A 403 response when `changes` touches a login key it may not, else None.
    A masked secret ("****") or an unchanged value is not a change."""
    from routes._shared import _is_remote_request

    def changed(k):
        v = changes[k]
        if k in _SENSITIVE_FIELDS and isinstance(v, str) and v.startswith("*"):
            return False
        return current.get(k) != v

    keys = [k for k in changes if k in _NEVER_PUT_KEYS | _MAC_ONLY_KEYS and changed(k)]
    never = [k for k in keys if k in _NEVER_PUT_KEYS]
    if never:
        return JSONResponse({"error": f"{never[0]} is not set through the config page."},
                            status_code=403)
    if codec_portable.WINDOWS and "auth_enabled" in keys and changes["auth_enabled"] and not current.get("auth_pin_hash"):
        return JSONResponse({"error": "No PIN is set, so nobody could log in. Run CODEC's setup again and choose one "
                             "(README, under Windows, has the line to run)."}, status_code=409)
    if keys and _is_remote_request(request):
        return JSONResponse({"error": codec_words.here("Login settings can be changed only on this Mac."),
                             "fields": sorted(keys)}, status_code=403)
    return None


def _validate_block(block: str, values) -> list:
    if not isinstance(values, dict):
        return [f"{block}: expected an object"]
    rules = NESTED_BLOCKS[block]
    errors = []
    for key, value in values.items():
        if block == "ui_prefs":
            if not isinstance(value, bool):
                errors.append(f"ui_prefs.{key}: expected true or false")
            continue
        if block == "chat_context":
            whole = isinstance(value, int) and not isinstance(value, bool)
            if value != "auto" and not (whole and 2000 <= value <= 1_048_576):
                errors.append(f'chat_context.{key}: expected "auto" or a whole number from 2000 to 1048576')
            continue
        rule = rules.get(key)
        if not rule:
            continue  # forward compat, like the flat rules
        expected, check, _default = rule
        if isinstance(value, bool) and expected is not bool:  # True is an int to Python
            errors.append(f"{block}.{key}: expected a number, got true/false")
            continue
        if not isinstance(value, expected):
            errors.append(f"{block}.{key}: wrong type ({type(value).__name__})")
            continue
        if check:
            ok, msg = check(value)
            if not ok:
                errors.append(f"{block}.{key} {msg}")
    return errors


def _read_config() -> dict:
    try:
        with open(config_path()) as f:
            cfg = json.load(f)
        return cfg if isinstance(cfg, dict) else {}
    except Exception:
        return {}


class _NotSaved(Exception):
    """Raised inside a config change to answer `response` and write nothing."""

    def __init__(self, response):
        super().__init__("not saved")
        self.response = response


def _save(change):
    """Run `change(config)` under the config lock (P-054). Returns (result, None),
    or (None, the JSONResponse to answer) when nothing was saved."""
    import codec_config
    try:
        return codec_config.update_config(change, path=config_path()), None
    except _NotSaved as stop:
        return None, stop.response
    except codec_config.ConfigUnreadable as e:
        return None, JSONResponse({"error": str(e)}, status_code=409)


def _server(url) -> tuple:
    parts = urlsplit(url.strip() if isinstance(url, str) else "")
    return parts.scheme.lower(), parts.netloc.lower()


def _part_with_key(config: dict, changes: dict) -> bool:
    """The stored model key goes to the server it was given for and to no other one: when the address names another
    server the key is removed before the new address is saved. True when a key was removed."""
    if "llm_base_url" not in changes or _server(changes["llm_base_url"]) == _server(config.get("llm_base_url")):
        return False
    import codec_setup
    had_key = bool(config.get("llm_api_key") or codec_setup.get_key())
    if codec_setup._store_key(""):
        raise _NotSaved(JSONResponse({"error": codec_setup._KEY_NOT_REMOVED_WINDOWS if codec_portable.WINDOWS
                                      else codec_setup._KEY_NOT_REMOVED}, status_code=409))
    if config.get("llm_api_key"):
        config["llm_api_key"] = ""
    return had_key


def _hotkey_clash(changes: dict, config: dict) -> list:
    """P-029: refuse a save that would give two hotkeys the same key."""
    if not any(k in changes for k in codec_hotkeys.FIELDS):
        return []
    keys = codec_hotkeys.names(config)
    keys.update({k: codec_hotkeys.normalize(changes[k]) for k in codec_hotkeys.FIELDS if k in changes})
    msg = codec_hotkeys.clash(keys)
    return [msg] if msg else []


def _validate_config_updates(flat: dict) -> list:
    """Validate flattened config values. Returns list of error strings."""
    errors = []
    for key, value in flat.items():
        rule = _VALIDATION_RULES.get(key)
        if not rule:
            continue  # allow unknown keys through (forward compat)
        expected_type, required, check_fn = rule
        # Skip masked sensitive values (client didn't change them)
        if key in _SENSITIVE_FIELDS and isinstance(value, str) and value.startswith("*"):
            continue
        if not isinstance(value, expected_type):
            errors.append(f"{key}: expected {expected_type.__name__ if isinstance(expected_type, type) else 'number'}, got {type(value).__name__}")
            continue
        if check_fn:
            ok, msg = check_fn(value)
            if not ok:
                errors.append(msg)
    return errors


# What a setting nobody saved means on Windows: no server of its own runs there until the user chooses it.
_WINDOWS_DEFAULTS = {"llm_provider": "ollama", "llm_base_url": "http://localhost:11434/v1", "vision_base_url": "",
                     "tts_engine": "disabled", "tts_url": "", "stt_engine": "disabled", "stt_url": "",
                     "wake_word_enabled": False}


@router.get("/api/config")
async def get_config():
    """Return full editable config for Settings UI (sensitive fields masked)."""
    import codec_setup
    config = {}
    try:
        with open(config_path()) as f:
            config = json.load(f)
    except Exception:
        pass
    if codec_portable.WINDOWS:
        config = {**_WINDOWS_DEFAULTS, **config}
    # Group into sections for the UI
    result = {
        "llm": {
            "llm_provider": config.get("llm_provider", "mlx"),
            "llm_model": config.get("llm_model", ""),
            "llm_base_url": config.get("llm_base_url", "http://localhost:8083/v1"),
            "llm_api_key": config.get("llm_api_key") or await asyncio.to_thread(codec_setup.get_key),
            "streaming": config.get("streaming", True),
        },
        "vision": {
            "vision_base_url": config.get("vision_base_url", "http://localhost:8083/v1"),
            "vision_model": config.get("vision_model", ""),
        },
        "tts": {
            "tts_engine": config.get("tts_engine", "kokoro"),
            "tts_url": config.get("tts_url", "http://localhost:8085/v1/audio/speech"),
            "tts_model": config.get("tts_model", ""),
            "tts_voice": config.get("tts_voice", "am_adam"),
            "tts_speed": config.get("tts_speed", 1.1),
        },
        "stt": {
            "stt_engine": config.get("stt_engine", "whisper_http"),
            "stt_url": config.get("stt_url", "http://localhost:8084/v1/audio/transcriptions"),
        },
        "keys": {
            "key_toggle": config.get("key_toggle", codec_hotkeys.DEFAULTS["key_toggle"]),
            "key_voice": config.get("key_voice", codec_hotkeys.DEFAULTS["key_voice"]),
            "key_text": config.get("key_text", codec_hotkeys.DEFAULTS["key_text"]),
        },
        "wake": {
            "wake_word_enabled": config.get("wake_word_enabled", True),
            "wake_phrases": config.get("wake_phrases", []),
            "wake_energy": config.get("wake_energy", 200),
        },
        "auth": {
            "auth_enabled": config.get("auth_enabled", False),
            "auth_session_hours": config.get("auth_session_hours", 24),
            "auth_passkey_login": config.get("auth_passkey_login", True),
            "dashboard_token": config.get("dashboard_token", ""),
        },
        "identity": {
            "agent_name": config.get("agent_name", "C"),
        },
    }
    # P2.10: the nested blocks, with defaults for fields the file does not have.
    for block, rules in NESTED_BLOCKS.items():
        saved = config.get(block) if isinstance(config.get(block), dict) else {}
        vals = {k: rule[2] for k, rule in rules.items()}
        vals.update({k: v for k, v in saved.items() if block in ("ui_prefs", "chat_context") or k in rules})
        result[block] = vals
    agent = config.get("vibe_agent")
    if not (isinstance(agent, dict) and "max_context_tokens" in agent):     # not set: what the model in use gets
        import codec_vibe_agent
        result["vibe_agent"]["max_context_tokens"] = await asyncio.to_thread(codec_vibe_agent.local_context)
    # Mask sensitive fields before sending to the client
    for section in result.values():
        if isinstance(section, dict):
            for key in section:
                if key in _SENSITIVE_FIELDS:
                    section[key] = _mask_sensitive(section[key])
    return result


@router.put("/api/config")
async def update_config(request: Request):
    """Update config.json from Settings UI with input validation."""
    try:
        updates = await request.json()
        if not isinstance(updates, dict):
            return JSONResponse({"error": "JSON object expected"}, status_code=400)
        import codec_setup
        # Flatten the old grouped sections for validation and merge; P2.10's
        # nested blocks are merged into their own block instead.
        flat, nested = {}, {}
        for section, section_vals in updates.items():
            if section in NESTED_BLOCKS:
                nested[section] = section_vals
            elif isinstance(section_vals, dict):
                for k, v in section_vals.items():
                    flat[k] = v
        # The model key is stored like every other secret, never in config.json. A masked one is not a new one.
        new_key = flat.pop("llm_api_key", None)
        if isinstance(new_key, str) and new_key.startswith("*"):
            new_key = None
        if new_key is not None:
            if not isinstance(new_key, str) or not (new_key.strip().isascii() and new_key.strip().isprintable()):
                return JSONResponse({"error": codec_setup._BAD_KEY}, status_code=422)
        moved = []

        def _apply(config):  # runs under the config lock, on the file as it is now
            refusal = _login_key_refusal(request, flat, config)
            if refusal is not None:
                raise _NotSaved(refusal)

            # Validate all incoming values
            errors = _validate_config_updates(flat)
            for block, vals in nested.items():
                errors += _validate_block(block, vals)
            if not errors:
                errors = _hotkey_clash(flat, config)
            if errors:
                raise _NotSaved(JSONResponse({"error": "Validation failed", "details": errors},
                                             status_code=422))

            if _part_with_key(config, flat):
                moved.append(True)
            if new_key is not None and config.get("llm_api_key"):
                config["llm_api_key"] = ""

            # Merge validated values, skipping masked sensitive fields
            changed = []
            for k, v in flat.items():
                # If a sensitive field is still masked, the user did not change it — skip
                if k in _SENSITIVE_FIELDS and isinstance(v, str) and v.startswith("*"):
                    continue
                config[k] = codec_hotkeys.normalize(v) if k in codec_hotkeys.FIELDS else v
                changed.append(k)
            for block, vals in nested.items():
                current = config.get(block) if isinstance(config.get(block), dict) else {}
                config[block] = {**current, **vals}
                changed += [f"{block}.{k}" for k in vals]
            return changed

        changed_keys, not_saved = _save(_apply)
        if not_saved is not None:
            return not_saved
        if new_key is not None:
            problem = await asyncio.to_thread(codec_setup._store_key, new_key.strip())
            if problem:
                return JSONResponse({"error": problem}, status_code=409)
            changed_keys.append("llm_api_key")
        return {
            "saved": True,
            "key_removed": bool(moved) and not new_key,
            "message": f"Configuration saved successfully ({len(changed_keys)} field(s) updated).",
            "updated_fields": changed_keys,
        }
    except json.JSONDecodeError:
        return JSONResponse({"error": "Invalid JSON in request body"}, status_code=400)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@router.get("/api/config/raw")
async def get_config_raw():
    """P2.10 Advanced editor: the whole config.json, secrets masked."""
    return {"config": _hide(_read_config()), "read_only": sorted(_RAW_READ_ONLY)}


@router.put("/api/config/raw")
async def put_config_raw(request: Request):
    """Merge an edited config.json. Keys in the body replace the saved ones; keys
    left out are kept (this never deletes a key); read-only keys stay as saved."""
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON in request body"}, status_code=400)
    edited = body.get("config") if isinstance(body, dict) else None
    if not isinstance(edited, dict):
        return JSONResponse({"error": "config must be a JSON object"}, status_code=400)

    def _apply(config):  # runs under the config lock, on the file as it is now
        refusal = _login_key_refusal(request, edited, config)
        if refusal is not None:
            raise _NotSaved(refusal)
        sent = _unhide(edited, config)
        changes = {k: v for k, v in sent.items() if k not in _RAW_READ_ONLY and config.get(k) != v}
        errors = _validate_config_updates({k: v for k, v in changes.items() if k not in NESTED_BLOCKS})
        for block in NESTED_BLOCKS:
            if block in changes:
                errors += _validate_block(block, changes[block])
        if not errors:
            errors = _hotkey_clash(changes, config)
        if errors:
            raise _NotSaved(JSONResponse({"error": "Validation failed", "details": errors},
                                         status_code=422))
        _part_with_key(config, changes)
        config.update(changes)
        return changes

    changes, not_saved = _save(_apply)
    if not_saved is not None:
        return not_saved
    return {"saved": True, "updated_fields": sorted(changes),
            "message": f"config.json saved ({len(changes)} key(s) changed)."}


# ── P-029: keyboard presets (Settings > Hotkeys and the first-run screen) ────

@router.get("/api/hotkeys/presets")
async def hotkey_presets():
    """The presets both pages offer, the three keys in use, and which preset that is."""
    return codec_hotkeys.presets_payload(_read_config())


@router.post("/api/hotkeys/preset")
async def apply_hotkey_preset(request: Request):
    """Write one preset's three keys at once, under the config lock."""
    try:
        body = await request.json()
    except Exception:
        body = None
    preset_id = str(body.get("preset") or "") if isinstance(body, dict) else ""
    keys = codec_hotkeys.preset(preset_id)
    if keys is None:
        return JSONResponse({"error": "Unknown keyboard preset."}, status_code=400)

    def _apply(config):  # runs under the config lock, on the file as it is now
        config.update(keys)
        return keys

    _, not_saved = _save(_apply)
    if not_saved is not None:
        return not_saved
    return {"saved": True, "preset": preset_id, "keys": keys,
            "message": "Saved. CODEC uses these keys after it restarts."}
