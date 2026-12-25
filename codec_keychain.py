"""macOS Keychain wrapper + headless fallback (Phase 1 Wave 2, PR-2B).

Closes audit findings D-8 (OAuth tokens plaintext) and D-15 partial
(`dashboard_token` + `llm_api_key`) per docs/audits/PHASE-1-SECURITY.md.
Three more secrets (`gemini_api_key`, `pexels_api_key`, `serper_api_key`,
`telegram.bot_token`, `auth_pin_hash`) are deferred to PR-2B-2.

## Production path (macOS Mac Studio)

Shells out to `/usr/bin/security`:
    security add-generic-password -s <service> -a <account> -w <value> -U
    security find-generic-password -s <service> -a <account> -w
    security delete-generic-password -s <service> -a <account>

`-w` provides the password as an argv (not via shell substitution / stdin),
so the secret never lands in shell history. `-U` upserts.

Locked Keychain returns exit code 51 ("user interaction not allowed").
Background daemons cannot prompt the user — the helper logs a CRITICAL,
emits a `keychain_locked` audit event, and returns None. The caller must
fall back to the cleartext source for that startup; the operator unlocks
Keychain on next login.

## Fallback path (headless Linux CI, no `/usr/bin/security`)

A 32-byte random key is generated at first use and stored at
`~/.codec/secret.key` (0600). Secrets are encrypted via a per-key XOR
stream cipher with PBKDF2-derived per-secret nonces. Stored at
`~/.codec/secrets.enc.json`. THIS IS FALLBACK-GRADE, NOT KEYCHAIN-GRADE —
it defends against casual file-read disclosure on a CI runner; it does
NOT defend against a determined attacker with shell access. The fallback
exists ONLY so tests can exercise the API on Linux CI without spurious
skips. CODEC's threat model assumes Keychain on the production Mac.

## Windows

The same store file, `~/.codec/secrets.enc.json`, holds each secret encrypted by Windows itself for this
Windows account (DPAPI, codec_dpapi), so there is no key file, and the file is of no use to another
account or on another computer. A secret Windows cannot open again reads as "there, but unreadable".

## Audit events

  keychain_set            on every set, ok/error
  keychain_get_missing    on FIRST read-miss per process per key (info);
                          repeat misses are negative-cached + stdlib DEBUG
  keychain_locked         on exit 51 from /usr/bin/security (warning)
  keychain_migration      on first migration from plaintext
"""
from __future__ import annotations

import base64
import getpass
import hashlib
import json
import logging
import os
import platform
import secrets
import stat
import subprocess
import time
from pathlib import Path
from typing import Callable, Optional

# P-081: the sidecar flock that serializes the fallback store's audit-secret
# bootstrap across processes. Stdlib-only, imports nothing from CODEC.
import codec_jsonstore
import codec_portable

try:
    from codec_audit import log_event as _kc_log_event
except Exception:  # pragma: no cover — audit must never break secret access
    def _kc_log_event(*a, **kw):
        pass

# ── Constants ─────────────────────────────────────────────────────────────────

_SERVICE_PREFIX = "ai.avadigital.codec"
_SECURITY_BIN = "/usr/bin/security"
_FALLBACK_KEY_PATH = Path(os.path.expanduser("~/.codec/secret.key"))
_FALLBACK_STORE_PATH = Path(os.path.expanduser("~/.codec/secrets.enc.json"))
_SECURITY_TIMEOUT = 5  # seconds

# Negative-result cache (2026-07 log review). Known-missing keys are cached
# for _NEGATIVE_TTL so hot callers (codec_config's 30s getter cache × N
# daemons) don't shell out to /usr/bin/security — and don't emit an audit
# line — on every poll. `keychain_get_missing` was 68% of the audit log
# (23k lines / 3 weeks) for the intentionally-absent `dashboard_token`.
# keychain_set / keychain_delete invalidate, so a freshly-stored secret is
# visible immediately within this process; a secret added by ANOTHER
# process (e.g. the operator via `security add-generic-password`) is picked
# up after at most _NEGATIVE_TTL seconds.
_NEGATIVE_CACHE: dict = {}   # key -> time.monotonic() of last confirmed miss
_NEGATIVE_TTL = 300.0        # seconds
_MISS_AUDITED: set = set()   # keys whose miss was already audited this process

_kc_std_log = logging.getLogger("codec.keychain")


def _invalidate_negative_cache(key: Optional[str] = None) -> None:
    """Drop negative-cache state (all keys, or one). set/delete call this;
    tests use it for isolation."""
    if key is None:
        _NEGATIVE_CACHE.clear()
        _MISS_AUDITED.clear()
    else:
        _NEGATIVE_CACHE.pop(key, None)
        _MISS_AUDITED.discard(key)

# Public key names (canonical). Keep this list in sync with documentation.
KEY_DASHBOARD_TOKEN = "dashboard_token"
KEY_LLM_API_KEY = "llm_api_key"
KEY_OAUTH_STATE = "oauth_state"
KEY_INTERNAL_TOKEN = "internal_token"  # PR-2D — localhost-only IPC auth
KEY_AUDIT_HMAC_SECRET = "audit_hmac_secret"  # PR-2E — audit log integrity
# PR-2B-2 — remaining provider secrets (closes D-15 fully)
KEY_GEMINI_API_KEY = "gemini_api_key"
KEY_PEXELS_API_KEY = "pexels_api_key"
KEY_SERPER_API_KEY = "serper_api_key"
KEY_TELEGRAM_BOT_TOKEN = "telegram_bot_token"
# R-03 — the paid app's licence key (was config.json:ava.license_key)
KEY_LICENSE_KEY = "license_key"


# ── Backend selection ────────────────────────────────────────────────────────


def is_keychain_available() -> bool:
    """True if real macOS Keychain via /usr/bin/security is reachable.
    Cached per-process (the answer doesn't change at runtime)."""
    if platform.system() != "Darwin":
        return False
    if not Path(_SECURITY_BIN).exists():
        return False
    # Don't run a live `security` probe here — it can prompt the user and
    # spam audit logs. Existence of the binary on Darwin is enough.
    return True


def store_name() -> str:
    """Where this computer keeps the secrets, for logs and health answers."""
    if is_keychain_available():
        return "keychain"
    return "dpapi" if codec_portable.WINDOWS else "fallback"


def _account() -> str:
    """Current macOS user — Keychain's `Account` field. Stable across runs."""
    try:
        return getpass.getuser()
    except Exception:
        return os.environ.get("USER") or "codec"


def _service(key: str) -> str:
    return f"{_SERVICE_PREFIX}.{key}"


# ── Keychain (macOS) backend ─────────────────────────────────────────────────


def _keychain_set(key: str, value: str) -> bool:
    """Write to macOS Keychain. Returns True on success."""
    try:
        r = subprocess.run(
            [_SECURITY_BIN, "add-generic-password",
             "-s", _service(key), "-a", _account(),
             "-w", value, "-U"],
            check=False, capture_output=True, text=True,
            timeout=_SECURITY_TIMEOUT,
        )
        if r.returncode == 0:
            return True
        if r.returncode == 51:
            _kc_log_event(
                "keychain_locked", source="codec-keychain",
                message=f"Keychain locked while setting {key!r}",
                level="warning", outcome="error",
                extra={"key": key, "operation": "set"},
            )
        return False
    except (subprocess.TimeoutExpired, OSError):
        return False


def _keychain_get(key: str) -> Optional[str]:
    """Read from macOS Keychain. None if missing, locked, or unavailable."""
    try:
        r = subprocess.run(
            [_SECURITY_BIN, "find-generic-password",
             "-s", _service(key), "-a", _account(), "-w"],
            check=False, capture_output=True, text=True,
            timeout=_SECURITY_TIMEOUT,
        )
        if r.returncode == 0:
            return r.stdout.rstrip("\n")
        if r.returncode == 51:
            _kc_log_event(
                "keychain_locked", source="codec-keychain",
                message=f"Keychain locked while reading {key!r}",
                level="warning", outcome="error",
                extra={"key": key, "operation": "get"},
            )
        return None
    except (subprocess.TimeoutExpired, OSError):
        return None


def _keychain_delete(key: str) -> bool:
    try:
        r = subprocess.run(
            [_SECURITY_BIN, "delete-generic-password",
             "-s", _service(key), "-a", _account()],
            check=False, capture_output=True, text=True,
            timeout=_SECURITY_TIMEOUT,
        )
        # exit 44 = entry not found; treat as success (idempotent)
        return r.returncode in (0, 44)
    except (subprocess.TimeoutExpired, OSError):
        return False


# ── Fallback (headless) backend ──────────────────────────────────────────────
#
# stdlib-only envelope obfuscation. Threat model: defend a CI runner from
# casual file-read disclosure. NOT crypto-grade against a determined
# attacker with shell access (XOR stream + per-secret nonce is reversible
# if the key file leaks). The real defense is Keychain on production.
#
# One lock for every write (docs/HEADLESS-SECRET-LOCK-DESIGN.md): creating
# secret.key and every load-change-save of secrets.enc.json run inside
# codec_jsonstore.file_lock(_FALLBACK_STORE_PATH), the same lock the audit
# secret path takes (P-081). The lock is not re-entrant, so code that already
# holds it calls the `_in_lock` helpers. Reads take no lock: every save is an
# atomic replace, and a read never creates the key.


def _fallback_key_in_lock() -> bytes:
    """Read the 32-byte fallback key, creating it (0600) if it is missing.
    The caller holds the store's file lock, so the check and the create
    cannot interleave with another process."""
    if not _FALLBACK_KEY_PATH.exists():
        _FALLBACK_KEY_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = _FALLBACK_KEY_PATH.with_suffix(".key.tmp")
        tmp.write_bytes(secrets.token_bytes(32))
        os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)
        os.replace(tmp, _FALLBACK_KEY_PATH)
    return _FALLBACK_KEY_PATH.read_bytes()


def _fallback_key() -> bytes:
    """Read / generate the 32-byte random fallback key. 0600 perms. A missing
    key is created under the store's file lock and checked again after the
    lock is taken, so processes starting together end with one key."""
    if _FALLBACK_KEY_PATH.exists():
        return _FALLBACK_KEY_PATH.read_bytes()
    with codec_jsonstore.file_lock(_FALLBACK_STORE_PATH):
        return _fallback_key_in_lock()


def _stream(key: bytes, nonce: bytes, length: int) -> bytes:
    """Derive a length-byte keystream from (key, nonce) via SHA-256 CTR.
    NOT a real stream cipher — provides obfuscation only."""
    out = bytearray()
    counter = 0
    while len(out) < length:
        out.extend(hashlib.sha256(key + nonce + counter.to_bytes(8, "big")).digest())
        counter += 1
    return bytes(out[:length])


def _fallback_load() -> dict:
    """Raises when the file is there but cannot be opened or is damaged: a save would wipe what it holds."""
    if not _FALLBACK_STORE_PATH.exists():
        return {}
    try:
        store = json.loads(_FALLBACK_STORE_PATH.read_text())
    except ValueError:
        store = None
    if not isinstance(store, dict):
        _kc_std_log.error("%s is damaged; no secret is read or saved until it is repaired or moved away",
                          _FALLBACK_STORE_PATH.name)
        raise ValueError("damaged secret store")
    return store


def _fallback_save(store: dict) -> None:
    codec_jsonstore.atomic_write_json(_FALLBACK_STORE_PATH, store)


def _seal(key: str, value: str) -> dict:
    """The store entry for one secret. The caller holds the store's file lock."""
    data = value.encode("utf-8")
    if codec_portable.WINDOWS:
        import codec_dpapi
        return {"d": base64.b64encode(codec_dpapi.protect(data, _service(key))).decode("ascii")}
    kbytes = _fallback_key_in_lock()
    nonce = secrets.token_bytes(16)
    cipher = bytes(a ^ b for a, b in zip(data, _stream(kbytes, nonce, len(data))))
    return {"n": nonce.hex(), "c": cipher.hex()}


def _unseal(key: str, entry: dict) -> str:
    """Raises when the entry cannot be opened."""
    if codec_portable.WINDOWS:
        import codec_dpapi
        return codec_dpapi.unprotect(base64.b64decode(entry["d"]), _service(key)).decode("utf-8")
    # Read only: no key file means nothing stored can be decoded, and a
    # read must not take the lock (the audit path already holds it).
    kbytes = _FALLBACK_KEY_PATH.read_bytes()
    nonce = bytes.fromhex(entry["n"])
    cipher = bytes.fromhex(entry["c"])
    return bytes(a ^ b for a, b in zip(cipher, _stream(kbytes, nonce, len(cipher)))).decode("utf-8")


def _fallback_set_in_lock(key: str, value: str) -> bool:
    """Store one secret. The caller holds the store's file lock (the audit
    secret path does). Silent: never emits an audit line."""
    try:
        entry = _seal(key, value)
        store = _fallback_load()
        store[key] = entry
        _fallback_save(store)
        return True
    except Exception:
        return False


def _fallback_set(key: str, value: str) -> bool:
    try:
        with codec_jsonstore.file_lock(_FALLBACK_STORE_PATH):
            return _fallback_set_in_lock(key, value)
    except Exception:
        return False


def _fallback_get(key: str) -> Optional[str]:
    try:
        entry = _fallback_load().get(key)
        return _unseal(key, entry) if entry else None
    except Exception:
        return None


def _fallback_delete(key: str) -> bool:
    try:
        with codec_jsonstore.file_lock(_FALLBACK_STORE_PATH):
            store = _fallback_load()
            store.pop(key, None)
            _fallback_save(store)
        return True
    except Exception:
        return False


# ── Public API ───────────────────────────────────────────────────────────────


def keychain_set(key: str, value: str) -> bool:
    """Store a secret. Returns True on success. Uses real Keychain on
    macOS, envelope-encrypted fallback elsewhere."""
    ok = _keychain_set(key, value) if is_keychain_available() else _fallback_set(key, value)
    if ok:
        _invalidate_negative_cache(key)
    _kc_log_event(
        "keychain_set", source="codec-keychain",
        message=f"Stored secret {key!r}" if ok else f"Failed to store secret {key!r}",
        level="info" if ok else "warning",
        outcome="ok" if ok else "error",
        extra={
            "key": key,
            "method": store_name(),
        },
    )
    return ok


def keychain_get(key: str) -> Optional[str]:
    """Read a secret. None if missing, locked, or unavailable.

    Misses are negative-cached for _NEGATIVE_TTL seconds (no re-probe, no
    re-emit) and audited as `keychain_get_missing` ONCE per process per
    key; later misses log at stdlib DEBUG only. See the cache block near
    the top of the module for the rationale + staleness bound."""
    import time as _time
    miss_ts = _NEGATIVE_CACHE.get(key)
    if miss_ts is not None and (_time.monotonic() - miss_ts) < _NEGATIVE_TTL:
        return None
    val = _keychain_get(key) if is_keychain_available() else _fallback_get(key)
    if val is None:
        _NEGATIVE_CACHE[key] = _time.monotonic()
        if key not in _MISS_AUDITED:
            _MISS_AUDITED.add(key)
            _kc_log_event(
                "keychain_get_missing", source="codec-keychain",
                message=f"Secret {key!r} not found",
                level="info", outcome="ok",
                extra={"key": key, "method": store_name()},
            )
        else:
            _kc_std_log.debug("Secret %r still missing (already audited)", key)
    else:
        _NEGATIVE_CACHE.pop(key, None)
    return val


def keychain_delete(key: str) -> bool:
    """Delete a secret. Idempotent (returns True if not present)."""
    _invalidate_negative_cache(key)
    return _keychain_delete(key) if is_keychain_available() else _fallback_delete(key)


def migrate_from_plaintext(
    key: str,
    current_value: str,
    blank_source_fn: Callable[[], None],
) -> bool:
    """Idempotent migration helper.

    If the key is already in Keychain → no-op, return False.
    If the key is missing AND current_value is empty → no-op, return False.
    Else: write current_value to Keychain, then call blank_source_fn().
    Returns True on successful first-time migration."""
    if keychain_get(key) is not None:
        return False
    if not current_value:
        return False
    if not keychain_set(key, current_value):
        _kc_log_event(
            "keychain_migration", source="codec-keychain",
            message=f"Failed to migrate {key!r}: keychain_set returned False",
            level="warning", outcome="error",
            extra={"key": key, "method": store_name()},
        )
        return False
    try:
        blank_source_fn()
    except Exception as e:
        _kc_log_event(
            "keychain_migration", source="codec-keychain",
            message=f"Migrated {key!r} but blank_source_fn failed: {e}",
            level="warning", outcome="error",
            extra={"key": key, "blank_error": str(e)[:200], "method": store_name()},
        )
        return False
    _kc_log_event(
        "keychain_migration", source="codec-keychain",
        message=f"Migrated {key!r} from plaintext to "
                f"{'Keychain' if is_keychain_available() else store_name()}",
        level="info", outcome="ok",
        extra={"key": key, "method": store_name()},
    )
    return True


# ── Convenience getters ──────────────────────────────────────────────────────


def get_dashboard_token() -> Optional[str]:
    return keychain_get(KEY_DASHBOARD_TOKEN)


def get_llm_api_key() -> Optional[str]:
    return keychain_get(KEY_LLM_API_KEY)


def get_oauth_state() -> Optional[str]:
    return keychain_get(KEY_OAUTH_STATE)


def set_oauth_state(serialized: str) -> bool:
    return keychain_set(KEY_OAUTH_STATE, serialized)


# ── Internal IPC token (PR-2D — closes D-11) ─────────────────────────────────
#
# Replaces the `X-Internal: codec` literal header trust. AuthMiddleware
# validates `X-Internal-Token: <hmac>` on every internal call; internal
# callers (heartbeat, scheduler, autopilot, observer, MCP, skills that
# talk to the dashboard) read this token via `get_internal_token()` and
# send it as a header. `hmac.compare_digest` is the constant-time
# comparison in AuthMiddleware — see codec_dashboard.py.
#
# Bootstrap: first call auto-generates a 32-byte URL-safe token and
# persists it to Keychain. Subsequent calls (cached 30s) return the
# stored token. Cache is invalidated by `_invalidate_internal_token_cache`
# (used by tests + by a hypothetical operator who rotates the token by
# deleting the Keychain entry).
#
# Cache lives here (not in codec_config) because internal_token has no
# plaintext-config fallback — it's purely Keychain-or-Keychain. The
# cache is process-local; cross-process callers each pay one
# /usr/bin/security shellout to warm their cache, then ~0 cost.

_INTERNAL_TOKEN_CACHE: dict = {"value": None, "ts": 0.0}
_INTERNAL_TOKEN_TTL = 30.0  # seconds


def _invalidate_internal_token_cache() -> None:
    """Drop the cached internal_token. Tests use this; an operator can
    force re-read by calling it after `security delete-generic-password`."""
    _INTERNAL_TOKEN_CACHE["value"] = None
    _INTERNAL_TOKEN_CACHE["ts"] = 0.0


def get_internal_token() -> Optional[str]:
    """Return the per-process internal IPC token. Bootstraps on first
    miss via a fresh 32-byte URL-safe token persisted to Keychain.
    30s in-memory cache.

    Returns None ONLY if Keychain is unavailable AND the autogen Keychain
    write fails — in that case the caller falls back to no-internal-auth
    (request is denied at the AuthMiddleware gate). Background daemons
    on a locked Keychain hit this path; they retry on the next request.
    """
    import time as _time
    now = _time.time()
    cached = _INTERNAL_TOKEN_CACHE
    if cached["value"] is not None and (now - cached["ts"]) < _INTERNAL_TOKEN_TTL:
        return cached["value"]

    token = keychain_get(KEY_INTERNAL_TOKEN)
    if token is None:
        # First-run bootstrap. URL-safe so it survives header transport.
        token = secrets.token_urlsafe(32)
        ok = keychain_set(KEY_INTERNAL_TOKEN, token)
        if ok:
            _kc_log_event(
                "internal_token_autogenerated",
                source="codec-keychain",
                message="Bootstrapped internal IPC token to Keychain",
                level="info",
                outcome="ok",
                extra={
                    "token_id_last8": token[-8:],
                    "method": store_name(),
                },
            )
        else:
            # Couldn't persist — use ephemeral so this process can still
            # talk to the dashboard, but the warning surfaces the gap.
            _kc_log_event(
                "internal_token_autogenerated",
                source="codec-keychain",
                message="Bootstrap failed to persist to Keychain — using ephemeral token",
                level="warning",
                outcome="error",
                extra={
                    "token_id_last8": token[-8:],
                    "method": "ephemeral",
                },
            )

    cached["value"] = token
    cached["ts"] = now
    return token


# ── Audit log HMAC secret (PR-2E — closes D-12) ──────────────────────────────
#
# Backs the per-line HMAC-SHA256 signature in `codec_audit._write`. The
# secret is 32 raw bytes stored hex-encoded in Keychain (binary in the
# Keychain `-w` argv would be brittle). Tampering with `~/.codec/audit.log`
# is detectable post-hoc via `codec_audit.verify_audit_log()` — an attacker
# would have to extract this secret from Keychain (D-8/D-15-grade compromise)
# before they could forge HMACs that pass verification.
#
# ## CRITICAL: silent path
# This function is called from inside `codec_audit._write` while the audit
# `_LOCK` is held. Calling `_kc_log_event` (the normal audit-emitting
# wrapper) would re-enter `_write` → deadlock on the non-reentrant lock,
# OR trigger infinite recursion as the new event needs an HMAC secret too.
# So this path uses *raw subprocess* calls and `stdlib logging` for
# visibility — NEVER `_kc_log_event`.
#
# ## Cache
# 5-minute TTL. Audit writes are hot (every tool call, every observation,
# every approval) so we amortize the `/usr/bin/security` shellout. Cache
# stores raw bytes; first call after process start pays one Keychain
# read; subsequent calls return cached bytes directly. Invalidated by
# `_invalidate_audit_hmac_cache` (used by tests).
#
# ## Keep the secret (P-081, docs/AUDIT-SECRET-KEEP-DESIGN.md)
# Only a real "not found" (exit 44) creates a secret, and it is created
# WITHOUT `-U`: if another daemon made it first the tool answers 45 and we
# use theirs. Locked (51), any other exit, a timeout or a value that is not
# hex return None (lines go out unsigned) and are not asked again for
# _AUDIT_HMAC_DOWN_TTL seconds. The fallback store does its read + create
# inside a sidecar file lock. Replacing the secret would make every line
# signed with the old one read as tampered.

_AUDIT_HMAC_CACHE: dict = {"value": None, "ts": 0.0}
_AUDIT_HMAC_TTL = 300.0  # 5 minutes — audit writes are hot
_AUDIT_HMAC_DOWN: dict = {"ts": None}  # clock time of the last None answer
_AUDIT_HMAC_DOWN_TTL = 30.0            # seconds before asking again
_audit_hmac_clock = time.monotonic     # tests replace it

_SEC_NOT_FOUND = 44  # errSecItemNotFound
_SEC_DUPLICATE = 45  # errSecDuplicateItem

_audit_kc_log = logging.getLogger("codec.keychain.audit_hmac")


def _invalidate_audit_hmac_cache() -> None:
    """Drop the cached audit HMAC secret and the 30 s retry wait. Tests use
    this; operators force re-read by calling it after rotating the entry."""
    _AUDIT_HMAC_CACHE["value"] = None
    _AUDIT_HMAC_CACHE["ts"] = 0.0
    _AUDIT_HMAC_DOWN["ts"] = None


def _audit_secret_read() -> tuple:
    """Read the audit secret without any audit emit. Returns (state, value)
    with state "ok" (value is the stored text), "missing" (Keychain exit 44,
    or no fallback file / entry) or "down" (locked, other exit, timeout,
    unreadable store). Only "missing" may lead to a new secret."""
    key = KEY_AUDIT_HMAC_SECRET
    if is_keychain_available():
        try:
            r = subprocess.run(
                [_SECURITY_BIN, "find-generic-password",
                 "-s", _service(key), "-a", _account(), "-w"],
                check=False, capture_output=True, text=True,
                timeout=_SECURITY_TIMEOUT,
            )
        except (subprocess.TimeoutExpired, OSError) as e:
            _audit_kc_log.warning("audit_hmac_secret read failed (%s); audit lines "
                                  "stay unsigned, next try in %ds",
                                  type(e).__name__, int(_AUDIT_HMAC_DOWN_TTL))
            return "down", None
        if r.returncode == 0:
            return "ok", r.stdout.rstrip("\n")
        if r.returncode == _SEC_NOT_FOUND:
            return "missing", None
        _audit_kc_log.warning("audit_hmac_secret read refused (security exit %d, "
                              "51 = locked); audit lines stay unsigned, next try in %ds",
                              r.returncode, int(_AUDIT_HMAC_DOWN_TTL))
        return "down", None
    if not _FALLBACK_STORE_PATH.exists():
        return "missing", None
    try:
        store = json.loads(_FALLBACK_STORE_PATH.read_text())
    except Exception:
        store = None
    if not isinstance(store, dict):
        _audit_kc_log.warning("fallback secret store unreadable; audit lines stay unsigned")
        return "down", None
    if key not in store:
        return "missing", None
    value = _fallback_get(key)  # silent: no _kc_log_event in the fallback helpers
    if value is None:
        _audit_kc_log.warning("audit_hmac_secret in the fallback store does not "
                              "decode; audit lines stay unsigned")
        return "down", None
    return "ok", value


def _audit_secret_create() -> Optional[str]:
    """Create a fresh audit secret, never overwriting one that exists.
    Returns the stored hex value (ours, or the one another process made
    first), or None. Silent: stdlib logging only."""
    new_hex = secrets.token_bytes(32).hex()
    key = KEY_AUDIT_HMAC_SECRET
    if is_keychain_available():
        try:
            r = subprocess.run(
                [_SECURITY_BIN, "add-generic-password",
                 "-s", _service(key), "-a", _account(), "-w", new_hex],
                check=False, capture_output=True, text=True,
                timeout=_SECURITY_TIMEOUT,
            )
            rc = r.returncode
        except (subprocess.TimeoutExpired, OSError):
            rc = None
        if rc == 0:
            _audit_kc_log.info("audit_hmac_secret bootstrapped (last8=%s, method=keychain)",
                               new_hex[-8:])
            return new_hex
        if rc == _SEC_DUPLICATE:
            state, value = _audit_secret_read()
            if state == "ok":
                _audit_kc_log.info("audit_hmac_secret was created by another process; using it")
                return value
        _audit_kc_log.warning("Failed to create audit_hmac_secret in the Keychain (%s); "
                              "audit lines stay unsigned, next try in %ds",
                              "timeout" if rc is None else f"exit {rc}",
                              int(_AUDIT_HMAC_DOWN_TTL))
        return None
    # Caller holds the fallback store's file lock, which is not re-entrant:
    # use the inner writer that does not take it.
    if _fallback_set_in_lock(key, new_hex):
        _audit_kc_log.info("audit_hmac_secret bootstrapped (last8=%s, method=%s)",
                           new_hex[-8:], store_name())
        return new_hex
    _audit_kc_log.warning("Failed to persist audit_hmac_secret to the fallback store; "
                          "audit lines stay unsigned")
    return None


def _audit_secret_load() -> Optional[str]:
    """Read the stored audit secret, creating it only when it is truly
    missing. On the fallback store the read and the create run inside one
    cross-process lock, re-reading inside it."""
    try:
        if is_keychain_available():
            state, value = _audit_secret_read()
            return _audit_secret_create() if state == "missing" else value
        with codec_jsonstore.file_lock(_FALLBACK_STORE_PATH):
            state, value = _audit_secret_read()
            return _audit_secret_create() if state == "missing" else value
    except Exception as e:
        _audit_kc_log.warning("audit_hmac_secret lookup failed (%s); audit lines "
                              "stay unsigned", type(e).__name__)
        return None


def get_audit_hmac_secret() -> Optional[bytes]:
    """Return the audit log HMAC secret as 32 raw bytes (suitable for
    direct use with `hmac.new(secret, msg, sha256)`).

    The first call on a machine without one creates a fresh 32-byte secret
    and stores it as hex (Keychain, or the fallback store on headless
    systems). Calls within the 5-minute cache window return the cached
    value. An existing secret is never replaced (P-081).

    Returns None when the secret cannot be read or created (Keychain
    locked, other error, timeout, corrupted value); that answer is kept
    for 30 s. `codec_audit._write` then writes the line with
    `hmac_status="unsigned_keychain_unavailable"` so `verify_audit_log()`
    classifies it as unsigned (rather than tampered).

    ## Silent path
    Bypasses `_kc_log_event` to avoid recursive audit emits (see module
    docstring for the rationale). Uses stdlib logging for visibility.
    """
    now = time.time()
    cached = _AUDIT_HMAC_CACHE
    if cached["value"] is not None and (now - cached["ts"]) < _AUDIT_HMAC_TTL:
        return cached["value"]
    down_ts = _AUDIT_HMAC_DOWN["ts"]
    if down_ts is not None and (_audit_hmac_clock() - down_ts) < _AUDIT_HMAC_DOWN_TTL:
        return None

    hex_value = _audit_secret_load()
    secret_bytes = None
    if hex_value is not None:
        try:
            secret_bytes = bytes.fromhex(hex_value) or None
        except ValueError:
            pass
        if secret_bytes is None:
            _audit_kc_log.error(
                "audit_hmac_secret is not valid hex (corrupted?) — audit lines stay "
                "unsigned. It is never replaced automatically; delete the entry to "
                "bootstrap fresh (lines signed with the old one then read as broken)."
            )
    if secret_bytes is None:
        _AUDIT_HMAC_DOWN["ts"] = _audit_hmac_clock()
        return None

    _AUDIT_HMAC_DOWN["ts"] = None
    cached["value"] = secret_bytes
    cached["ts"] = now
    return secret_bytes
