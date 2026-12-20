"""Shared fakes for the outside approvals tests (docs/GATE-HANDSHAKE-DESIGN.md).

`outside` points every store and the config at tmp_path, records pushes instead of sending them and
gives a signed-in TestClient over routes/outside.py. `SoftKey` is a software passkey (EC P-256 or
RSA 2048) that answers WebAuthn ceremonies the way a browser would: never a real device.
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
from datetime import datetime
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient

ORIGIN = "http://testserver"      # TestClient's own origin; its rp id is "testserver"
RP_ID = "testserver"
UP, UV, AT = 0x01, 0x04, 0x40


def b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


class SoftKey:
    def __init__(self, alg: int = -7):
        self.alg = alg
        self.key = ec.generate_private_key(ec.SECP256R1()) if alg == -7 else rsa.generate_private_key(65537, 2048)
        self.raw_id = secrets.token_bytes(16)
        self.id = b64u(self.raw_id)
        self.count = 0

    @property
    def spki(self) -> bytes:
        return self.key.public_key().public_bytes(serialization.Encoding.DER,
                                                  serialization.PublicFormat.SubjectPublicKeyInfo)

    def _sign(self, data: bytes) -> bytes:
        if self.alg == -7:
            return self.key.sign(data, ec.ECDSA(hashes.SHA256()))
        return self.key.sign(data, padding.PKCS1v15(), hashes.SHA256())

    def create(self, challenge, origin=ORIGIN, rp_id=RP_ID, flags=UP | UV | AT, kind="webauthn.create",
               named_id=None, count=0) -> dict:
        cd = json.dumps({"type": kind, "challenge": challenge, "origin": origin}).encode()
        cid = self.raw_id if named_id is None else named_id
        ad = (hashlib.sha256(rp_id.encode()).digest() + bytes([flags]) + count.to_bytes(4, "big") + bytes(16)
              + len(cid).to_bytes(2, "big") + cid + b"\xa0")
        return {"credential_id": self.id, "client_data_json": b64u(cd), "authenticator_data": b64u(ad),
                "public_key": b64u(self.spki), "public_key_algorithm": self.alg}

    def get(self, challenge, origin=ORIGIN, rp_id=RP_ID, flags=UP | UV, count=None, kind="webauthn.get",
            cross_origin=False) -> dict:
        if count is None:
            self.count += 1
            count = self.count
        client = {"type": kind, "challenge": challenge, "origin": origin}
        if cross_origin:
            client["crossOrigin"] = True
        cd = json.dumps(client).encode()
        ad = hashlib.sha256(rp_id.encode()).digest() + bytes([flags]) + count.to_bytes(4, "big")
        return {"credential_id": self.id, "client_data_json": b64u(cd), "authenticator_data": b64u(ad),
                "signature": b64u(self._sign(ad + hashlib.sha256(cd).digest()))}


def write_config(tmp_path, monkeypatch, **gate) -> dict:
    import codec_config
    settings = {"key_file": str(tmp_path / "gate" / "codec-caller.key"), "live_origin": "http://127.0.0.1:9",
                "cli": str(tmp_path / "gate-cli"), **gate}
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"outside": {"callers": {"gate": settings}}}))
    monkeypatch.setattr(codec_config, "CONFIG_PATH", str(cfg))
    return settings


@pytest.fixture
def outside(tmp_path, monkeypatch):
    import codec_outside
    import codec_outside_live
    import codec_passkeys
    import codec_push
    import routes._shared as shared
    import routes.outside as ro
    monkeypatch.delenv("OUTSIDE_APPROVALS_ENABLED", raising=False)
    store = tmp_path / "codec"
    store.mkdir()
    monkeypatch.setattr(codec_outside, "CALLERS_PATH", str(store / "outside_callers.json"))
    monkeypatch.setattr(codec_outside, "APPROVALS_PATH", str(store / "outside_approvals.json"))
    monkeypatch.setattr(codec_outside, "HANDOFFS_PATH", str(store / "outside_handoffs.json"))
    monkeypatch.setattr(codec_passkeys, "STORE_PATH", str(store / "passkeys.json"))
    monkeypatch.setattr(codec_passkeys, "_challenges", {})
    monkeypatch.setattr(codec_outside_live, "_cookies", {})
    pushes: list = []
    monkeypatch.setattr(codec_push, "notify", pushes.append)
    mails: list = []
    monkeypatch.setattr(codec_outside, "_send_gmail", lambda to, subject, text: mails.append((to, subject, text)))
    import routes.auth as auth
    monkeypatch.setattr(shared, "_pin_attempts", {})
    monkeypatch.setattr(auth, "_global_fails", [])
    settings = write_config(tmp_path, monkeypatch)
    app = FastAPI()
    app.include_router(ro.router)
    client = TestClient(app)
    token = secrets.token_hex(32)
    monkeypatch.setitem(shared._auth_sessions, token, {"created": datetime.now()})
    owner = TestClient(app)
    owner.cookies.set("codec_session", token)
    key = secrets.token_hex(32)
    codec_outside._write(codec_outside.CALLERS_PATH, {"callers": {"gate": {
        "sha256": hashlib.sha256(key.encode()).hexdigest(), "added_at": "2026-12-20T12:00:00",
        "key_file": settings["key_file"]}}})
    return SimpleNamespace(mod=codec_outside, client=client, owner=owner, key=key, headers={"x-gate-key": key},
                           pushes=pushes, mails=mails, store=store, tmp=tmp_path, settings=settings, app=app)


def write_body(**over) -> dict:
    body = {"site": "github", "action": "comment", "params": {"issue": 3, "text": "Looks good"},
            "summary": "Comment Looks good on issue 3 of the gate repository"}
    body.update(over)
    return body


def ask(o, **over) -> dict:
    """A new approval through the caller route; returns its answer."""
    r = o.client.post("/api/outside/v1/approvals", json={"principal": "claude-code", **write_body(**over)},
                      headers=o.headers)
    assert r.status_code == 201, r.text
    return r.json()


def sign_in_passkey(o, key: SoftKey) -> str:
    """Store `key` as a passkey through the real register routes (PIN mocked right)."""
    import routes.auth as auth
    from pytest import MonkeyPatch
    with MonkeyPatch.context() as mp:
        mp.setattr(auth, "AUTH_PIN_HASH", "set")
        mp.setattr("codec_pinhash.verify_pin", lambda pin, h: pin == "1234")
        begin = o.owner.post("/api/passkeys/register/begin", json={"name": "Phone", "pin": "1234"})
    assert begin.status_code == 200, begin.text
    r = o.owner.post("/api/passkeys/register/finish", json=key.create(begin.json()["challenge"]))
    assert r.status_code == 200, r.text
    return r.json()["id"]
