"""The owner's passkeys (WebAuthn): outside approvals (docs/GATE-HANDSHAKE-DESIGN.md section 3)
and the login page (docs/PASSKEY-LOGIN-DESIGN.md).

No CBOR, no attestation, no new dependency: the page sends the SPKI public key from the
browser's `getPublicKey()` at registration, and assertions are checked with `cryptography`
(ES256 and RS256 over authenticatorData || sha256(clientDataJSON)).

- STORE_PATH (0600, atomic, under file_lock): credential id, SPKI key, algorithm, name, origin,
  rp id, sign count, added and last used. Each origin has its own passkeys.
- Challenges live in memory only, single use, CHALLENGE_TTL_S, bound to a purpose, the data it
  protects (for an approval: its id and digest), the rp id and the origin.
- A login challenge is the exception: anyone may ask for one, so it is signed instead of kept
  (`_login_challenge`), and a stranger cannot push out the owner's open challenges.
- An assertion needs type webauthn.get, the issued challenge, the request's origin, the rp id
  hash, the UP and UV flags, a valid signature, and a sign count that grows once it is above 0.

Every add or remove pushes `passkey_changed` and writes an audit line (ids only).
Residual risk (accepted by the owner, 20 Dec 2026): code running as the owner can edit this file.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import threading
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

import codec_jsonstore
import codec_words

STORE_PATH = os.path.expanduser("~/.codec/passkeys.json")
CHALLENGE_TTL_S = 120
TIMEOUT_MS = 120_000
MAX_PASSKEYS = 20
MAX_CHALLENGES = 64
ALGS = (-7, -257)          # ES256, RS256
_UP, _UV, _AT = 0x01, 0x04, 0x40

LOGIN = "login"            # the purpose of a login assertion

_challenges: Dict[str, Dict[str, Any]] = {}
_login_key = secrets.token_bytes(32)      # made at each start: a restart ends the open login challenges
_login_used: Dict[bytes, float] = {}      # login challenge -> when it expires
_lock = threading.Lock()


class PasskeyError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def unb64u(text: Any) -> bytes:
    if not isinstance(text, str) or len(text) > 16384:
        raise PasskeyError("invalid", "a field is not base64url text")
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (ValueError, TypeError):
        raise PasskeyError("invalid", "a field is not base64url text") from None


def rp_for(scheme: str, host: str) -> tuple:
    """(origin, rp id) for a request that came on scheme://host. An IP address cannot hold a passkey."""
    host = (host or "").strip().lower()
    name = host[1:host.find("]")] if host.startswith("[") else host.rsplit(":", 1)[0] if host.count(":") == 1 else host
    try:
        ipaddress.ip_address(name)
        raise PasskeyError("ip_host", codec_words.here(
            "A passkey needs a name, not an address: open CODEC at localhost on this Mac."))
    except ValueError:
        pass
    if not name:
        raise PasskeyError("invalid", "the request has no host")
    return f"{scheme}://{host}", name


def _audit(event: str, extra: Dict[str, Any]) -> None:
    try:
        from codec_audit import log_event
        log_event(event, "codec-passkeys", event.replace("_", " "), extra=extra, level="warning")
    except Exception:
        pass


def _changed() -> None:
    try:
        import codec_push
        codec_push.notify("passkey_changed")
    except Exception:
        pass


# ── store ───────────────────────────────────────────────────────────────────

def _read() -> dict:
    try:
        with open(STORE_PATH, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(data: dict) -> None:
    os.makedirs(os.path.dirname(STORE_PATH), mode=0o700, exist_ok=True)
    codec_jsonstore.atomic_write_json(STORE_PATH, data)


def _keys(data: dict) -> List[dict]:
    return [k for k in (data.get("passkeys") or []) if isinstance(k, dict)]


def list_passkeys() -> List[dict]:
    return [{"id": k.get("id"), "name": k.get("name"), "origin": k.get("origin"), "added_at": k.get("added_at"),
             "last_used": k.get("last_used")} for k in _keys(_read())]


def for_rp(rp_id: str, origin: str) -> List[dict]:
    return [k for k in _keys(_read()) if k.get("rp_id") == rp_id and k.get("origin") == origin]


def _user_id() -> str:
    """One random user handle for the owner, made once."""
    with codec_jsonstore.file_lock(STORE_PATH):
        data = _read()
        uid = data.get("user_id")
        if not isinstance(uid, str) or not uid:
            uid = b64u(secrets.token_bytes(16))
            data["user_id"] = uid
            data.setdefault("passkeys", [])
            _write(data)
    return uid


def remove(cred_id: str) -> bool:
    with codec_jsonstore.file_lock(STORE_PATH):
        data = _read()
        keys = _keys(data)
        kept = [k for k in keys if k.get("id") != cred_id]
        if len(kept) == len(keys):
            return False
        data["passkeys"] = kept
        _write(data)
    _audit("passkey_removed", {"credential": str(cred_id)[:16]})
    _changed()
    return True


# ── challenges ──────────────────────────────────────────────────────────────

def issue(purpose: str, data: str, rp_id: str, origin: str, material: bytes = b"", extra: Optional[dict] = None) -> str:
    """A fresh challenge: sha256(material || 32 random bytes), single use, CHALLENGE_TTL_S."""
    if purpose == LOGIN:
        return _login_challenge(rp_id, origin)
    challenge = b64u(hashlib.sha256(material + secrets.token_bytes(32)).digest())
    now = time.time()
    with _lock:
        for c in [c for c, v in _challenges.items() if v["until"] <= now]:
            del _challenges[c]
        while len(_challenges) >= MAX_CHALLENGES:
            del _challenges[next(iter(_challenges))]
        _challenges[challenge] = {"purpose": purpose, "data": data, "rp_id": rp_id, "origin": origin,
                                  "until": now + CHALLENGE_TTL_S, "extra": dict(extra or {})}
    return challenge


def _login_mac(head: bytes, rp_id: str, origin: str) -> bytes:
    return hmac.new(_login_key, json.dumps([LOGIN, rp_id, origin, head.hex()]).encode(), hashlib.sha256).digest()


def _login_challenge(rp_id: str, origin: str) -> str:
    """expiry (8 bytes) || 16 random bytes || HMAC over both, the purpose, the rp id and the origin. Nothing is kept."""
    head = int(time.time() + CHALLENGE_TTL_S).to_bytes(8, "big") + secrets.token_bytes(16)
    return b64u(head + _login_mac(head, rp_id, origin))


def _take_login(challenge: str, rp_id: str, origin: str) -> Optional[dict]:
    try:
        raw = unb64u(challenge)
    except PasskeyError:
        return None
    now, until = time.time(), int.from_bytes(raw[:8], "big")
    if len(raw) != 56 or until <= now or not hmac.compare_digest(raw[24:], _login_mac(raw[:24], rp_id, origin)):
        return None
    with _lock:
        for c in [c for c, t in _login_used.items() if t <= now]:
            del _login_used[c]
        if raw in _login_used:
            return None
        _login_used[raw] = until
    return {}


def _take(challenge: Any, purpose: str, data: str, rp_id: str, origin: str) -> Optional[dict]:
    """Use a challenge once; its record when it matches. It is gone afterwards, whatever the answer."""
    if not isinstance(challenge, str):
        return None
    if purpose == LOGIN:
        return _take_login(challenge, rp_id, origin)
    with _lock:
        got = _challenges.pop(challenge, None)
    ok = bool(got and got["until"] > time.time() and got["purpose"] == purpose and got["data"] == data
              and got["rp_id"] == rp_id and got["origin"] == origin)
    return got if ok else None


def _client_data(raw: bytes, kind: str, purpose: str, data: str, rp_id: str, origin: str) -> dict:
    try:
        cd = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise PasskeyError("invalid", "clientDataJSON is not JSON") from None
    if not isinstance(cd, dict):
        raise PasskeyError("invalid", "clientDataJSON is not an object")
    got = _take(cd.get("challenge"), purpose, data, rp_id, origin)   # first, so a refused answer still uses it
    if cd.get("type") != kind:
        raise PasskeyError("refused", "wrong ceremony type")
    if got is None:
        raise PasskeyError("challenge", "the challenge is unknown, used, expired or for something else")
    if cd.get("origin") != origin or cd.get("crossOrigin") is True:
        raise PasskeyError("origin", "the passkey answered for another origin")
    return got


def _auth_data(raw: bytes, rp_id: str) -> tuple:
    if len(raw) < 37:
        raise PasskeyError("invalid", "authenticatorData is too short")
    if not hmac.compare_digest(raw[:32], hashlib.sha256(rp_id.encode()).digest()):
        raise PasskeyError("rp_id", "the passkey answered for another site")
    flags = raw[32]
    if not flags & _UP or not flags & _UV:
        raise PasskeyError("uv", "the passkey did not verify the user (fingerprint, face or PIN)")
    return flags, int.from_bytes(raw[33:37], "big")


def _load_key(spki: bytes, alg: int):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec, rsa
    try:
        key = serialization.load_der_public_key(spki)
    except Exception:
        raise PasskeyError("invalid", "the public key is not SPKI") from None
    if alg == -7 and isinstance(key, ec.EllipticCurvePublicKey) and isinstance(key.curve, ec.SECP256R1):
        return key
    if alg == -257 and isinstance(key, rsa.RSAPublicKey) and key.key_size >= 2048:
        return key
    raise PasskeyError("invalid", "only ES256 (P-256) and RS256 (2048 bits or more) passkeys are accepted")


def _verify_signature(spki: bytes, alg: int, signature: bytes, signed: bytes) -> None:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec, padding
    key = _load_key(spki, alg)
    try:
        if alg == -7:
            key.verify(signature, signed, ec.ECDSA(hashes.SHA256()))
        else:
            key.verify(signature, signed, padding.PKCS1v15(), hashes.SHA256())
    except InvalidSignature:
        raise PasskeyError("signature", "the signature does not match") from None


# ── ceremonies ──────────────────────────────────────────────────────────────

def register_options(rp_id: str, origin: str, name: str = "") -> dict:
    """POST /api/passkeys/register/begin (after the session and PIN checks in the route)."""
    label = " ".join(str(name or "").split())[:60] or "Passkey"
    challenge = issue("register", "", rp_id, origin, extra={"name": label})
    return {
        "challenge": challenge,
        "rp": {"id": rp_id, "name": "CODEC"},
        "user": {"id": _user_id(), "name": "owner", "displayName": "CODEC owner"},
        "pub_key_cred_params": [{"type": "public-key", "alg": -7}, {"type": "public-key", "alg": -257}],
        "exclude_credentials": [{"id": k["id"], "type": "public-key"} for k in for_rp(rp_id, origin)],
        "timeout_ms": TIMEOUT_MS,
        "user_verification": "required",
    }


def register(rp_id: str, origin: str, body: dict) -> str:
    """POST /api/passkeys/register/finish. Returns the new credential id."""
    cred_id = body.get("credential_id")
    raw_id = unb64u(cred_id)
    cd = unb64u(body.get("client_data_json"))
    ad = unb64u(body.get("authenticator_data"))
    spki = unb64u(body.get("public_key"))
    alg = body.get("public_key_algorithm")
    if not raw_id or len(raw_id) > 1023:
        raise PasskeyError("invalid", "the credential id is not valid")
    label = _client_data(cd, "webauthn.create", "register", "", rp_id, origin)["extra"].get("name") or "Passkey"
    flags, count = _auth_data(ad, rp_id)
    # The attested credential data names the same credential id (aaguid 16, length 2, id).
    if not flags & _AT or len(ad) < 55 or ad[55:55 + int.from_bytes(ad[53:55], "big")] != raw_id:
        raise PasskeyError("invalid", "the authenticator data does not name this credential")
    if alg not in ALGS or isinstance(alg, bool):
        raise PasskeyError("invalid", "only ES256 and RS256 passkeys are accepted")
    _load_key(spki, alg)
    clean = b64u(raw_id)
    with codec_jsonstore.file_lock(STORE_PATH):
        data = _read()
        keys = _keys(data)
        if any(k.get("id") == clean for k in keys):
            raise PasskeyError("exists", "this passkey is already stored")
        if len(keys) >= MAX_PASSKEYS:
            raise PasskeyError("full", f"at most {MAX_PASSKEYS} passkeys")
        keys.append({"id": clean, "name": label, "origin": origin, "rp_id": rp_id, "public_key": b64u(spki),
                     "alg": alg, "sign_count": count, "added_at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
                     "last_used": None})
        data["passkeys"] = keys
        _write(data)
    _audit("passkey_added", {"credential": clean[:16], "rp_id": rp_id, "alg": alg})
    _changed()
    return clean


def assertion_options(purpose: str, data: str, rp_id: str, origin: str, material: bytes = b"") -> dict:
    keys = for_rp(rp_id, origin)
    if not keys:
        raise PasskeyError("no_passkey", "Add a passkey in Settings first")
    return {"challenge": issue(purpose, data, rp_id, origin, material), "rp_id": rp_id,
            "allow_credentials": [{"id": k["id"], "type": "public-key"} for k in keys],
            "timeout_ms": TIMEOUT_MS, "user_verification": "required"}


def login_options(rp_id: str, origin: str) -> dict:
    """POST /api/auth/passkey/begin, before any login: names no credential, the browser finds the passkey itself."""
    return {"challenge": issue(LOGIN, "", rp_id, origin), "rp_id": rp_id, "allow_credentials": [],
            "timeout_ms": TIMEOUT_MS, "user_verification": "required"}


def verify(purpose: str, data: str, rp_id: str, origin: str, body: dict) -> str:
    """Check one assertion; returns the credential id that signed. Raises PasskeyError."""
    cred_id = body.get("credential_id")
    cd = unb64u(body.get("client_data_json"))
    ad = unb64u(body.get("authenticator_data"))
    sig = unb64u(body.get("signature"))
    key = next((k for k in for_rp(rp_id, origin) if k.get("id") == cred_id), None)
    if key is None:
        if purpose != LOGIN:      # a stranger's unknown key must leave nothing behind
            _take(_challenge_of(cd), purpose, data, rp_id, origin)     # an unknown key still uses up the challenge
        raise PasskeyError("no_passkey" if not for_rp(rp_id, origin) else "unknown_key",
                           "Add a passkey in Settings first" if not for_rp(rp_id, origin)
                           else "this passkey is not stored for this address")
    _client_data(cd, "webauthn.get", purpose, data, rp_id, origin)
    _flags, count = _auth_data(ad, rp_id)
    _verify_signature(unb64u(key.get("public_key")), int(key.get("alg") or 0), sig, ad + hashlib.sha256(cd).digest())
    with codec_jsonstore.file_lock(STORE_PATH):
        store = _read()
        keys = _keys(store)
        cur = next((k for k in keys if k.get("id") == cred_id), None)
        if cur is None:
            raise PasskeyError("unknown_key", "this passkey was removed")
        stored = int(cur.get("sign_count") or 0)
        if stored > 0 and count <= stored:
            raise PasskeyError("sign_count", "the passkey's counter went back: it may have been copied")
        cur["sign_count"] = count
        cur["last_used"] = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        store["passkeys"] = keys
        _write(store)
    return str(cred_id)


def _challenge_of(cd: bytes) -> Optional[str]:
    try:
        got = json.loads(cd.decode("utf-8"))
        return got.get("challenge") if isinstance(got, dict) else None
    except (ValueError, UnicodeDecodeError):
        return None
