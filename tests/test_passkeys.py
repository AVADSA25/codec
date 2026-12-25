"""Passkeys and the owner's tap (docs/GATE-HANDSHAKE-DESIGN.md section 3).

Software keys (EC P-256 and RSA 2048), never a device. Register needs the session and the PIN typed
again; approve needs a fresh assertion with user verification, for this origin and rp id, over the
challenge issued for this approval, with a growing sign count. Owner routes refuse the internal token,
a Bearer token and a request without a session.
"""
from __future__ import annotations

import json
import os
import stat

import pytest

from outside_fakes import ORIGIN, RP_ID, UP, UV, SoftKey, ask, outside, sign_in_passkey, write_body  # noqa: F401


def _challenge(o, aid):
    r = o.owner.post(f"/api/outside/approvals/{aid}/challenge", json={})
    assert r.status_code == 200, r.text
    return r.json()


def _use(o, aid):
    return o.client.post(f"/api/outside/v1/approvals/{aid}/use", json=write_body(), headers=o.headers)


# ── rp id ──

@pytest.mark.parametrize("host,want", [("localhost:8090", ("http://localhost:8090", "localhost")),
                                       ("codec.example.org", ("https://codec.example.org", "codec.example.org"))])
def test_rp_is_the_request_host(host, want):
    import codec_passkeys
    scheme = want[0].split(":")[0]
    assert codec_passkeys.rp_for(scheme, host) == want


@pytest.mark.parametrize("host", ["127.0.0.1:8090", "[::1]:8090", "10.0.0.5"])
def test_an_ip_address_cannot_hold_a_passkey(host):
    import codec_passkeys
    with pytest.raises(codec_passkeys.PasskeyError) as exc:
        codec_passkeys.rp_for("http", host)
    assert exc.value.code == "ip_host"


# ── register ──

def test_register_needs_the_pin(outside, monkeypatch):
    import routes.auth as auth
    monkeypatch.setattr(auth, "AUTH_PIN_HASH", "")
    r = outside.owner.post("/api/passkeys/register/begin", json={"name": "Phone", "pin": ""})
    assert r.status_code == 400 and r.json()["code"] == "no_pin" and "PIN" in r.json()["error"]
    monkeypatch.setattr(auth, "AUTH_PIN_HASH", "set")
    monkeypatch.setattr("codec_pinhash.verify_pin", lambda pin, h: pin == "1234")
    r = outside.owner.post("/api/passkeys/register/begin", json={"name": "Phone", "pin": "0000"})
    assert r.status_code == 403 and r.json()["code"] == "pin"
    for _ in range(4):
        outside.owner.post("/api/passkeys/register/begin", json={"name": "Phone", "pin": "0000"})
    r = outside.owner.post("/api/passkeys/register/begin", json={"name": "Phone", "pin": "1234"})
    assert r.status_code == 429 and r.json()["code"] == "rate"        # the PIN route's lockout


def test_register_options_shape(outside, monkeypatch):
    import routes.auth as auth
    monkeypatch.setattr(auth, "AUTH_PIN_HASH", "set")
    monkeypatch.setattr("codec_pinhash.verify_pin", lambda pin, h: True)
    got = outside.owner.post("/api/passkeys/register/begin", json={"name": "Phone", "pin": "1"}).json()
    assert got["rp"] == {"id": RP_ID, "name": "CODEC"} and got["user"]["id"] and got["timeout_ms"] == 120000
    assert [p["alg"] for p in got["pub_key_cred_params"]] == [-7, -257] and got["exclude_credentials"] == []


@pytest.mark.parametrize("alg", [-7, -257])
def test_register_stores_the_key_0600_and_pushes(outside, alg):
    key = SoftKey(alg)
    cid = sign_in_passkey(outside, key)
    assert cid == key.id
    import codec_passkeys
    assert stat.S_IMODE(os.stat(codec_passkeys.STORE_PATH).st_mode) == 0o600
    listed = outside.owner.get("/api/passkeys").json()
    assert listed["rp_id"] == RP_ID
    assert [(p["id"], p["name"], p["origin"]) for p in listed["passkeys"]] == [(key.id, "Phone", ORIGIN)]
    assert outside.pushes == ["passkey_changed"]
    assert outside.owner.delete(f"/api/passkeys/{key.id}").json() == {"ok": True}
    assert outside.pushes == ["passkey_changed", "passkey_changed"]
    assert outside.owner.delete(f"/api/passkeys/{key.id}").status_code == 404


def test_register_refuses_a_wrong_ceremony(outside, monkeypatch):
    import routes.auth as auth
    monkeypatch.setattr(auth, "AUTH_PIN_HASH", "set")
    monkeypatch.setattr("codec_pinhash.verify_pin", lambda pin, h: True)
    key = SoftKey()

    def begin():
        return outside.owner.post("/api/passkeys/register/begin", json={"name": "x", "pin": "1"}).json()["challenge"]

    cases = [
        (dict(kind="webauthn.get"), "refused"),
        (dict(origin="http://evil.test"), "origin"),
        (dict(rp_id="evil.test"), "rp_id"),
        (dict(flags=UP | 0x40), "uv"),
        (dict(named_id=b"another-id"), "invalid"),
    ]
    for over, code in cases:
        r = outside.owner.post("/api/passkeys/register/finish", json=key.create(begin(), **over))
        assert r.json()["code"] == code, (over, r.json())
    r = outside.owner.post("/api/passkeys/register/finish", json=key.create("not-issued"))
    assert r.json()["code"] == "challenge"
    c = begin()
    assert outside.owner.post("/api/passkeys/register/finish", json=key.create(c)).status_code == 200
    r = outside.owner.post("/api/passkeys/register/finish", json=key.create(c))      # replay
    assert r.json()["code"] == "challenge"
    assert outside.owner.get("/api/passkeys").json()["passkeys"][0]["id"] == key.id


# ── the owner routes refuse what local programs hold ──

def test_owner_routes_refuse_internal_token_bearer_and_no_session(outside):
    from fastapi.testclient import TestClient
    aid = ask(outside)["id"]
    paths = [("post", f"/api/outside/approvals/{aid}/challenge"), ("post", f"/api/outside/approvals/{aid}/approve"),
             ("post", f"/api/outside/approvals/{aid}/decline"), ("post", f"/api/outside/handoffs/{'a' * 32}/mac"),
             ("get", "/api/passkeys"), ("post", "/api/passkeys/register/begin"), ("delete", "/api/passkeys/x"),
             ("get", "/api/outside/callers"), ("post", "/api/outside/callers"), ("get", f"/api/outside/live/{'a' * 32}/frames"),
             ("post", f"/api/outside/live/{'a' * 32}/tap")]
    anon = TestClient(outside.app)
    for method, path in paths:
        for headers in ({"x-internal-token": "t"}, {"authorization": "Bearer t"}):
            r = getattr(outside.owner, method)(path, headers=headers)
            assert r.status_code == 403 and r.json()["code"] == "refused", (path, headers)
        assert getattr(anon, method)(path).status_code == 401, path
    assert outside.mod.pending_approval(aid)["status"] == "pending"


def test_owner_routes_404_with_the_kill_switch(outside, monkeypatch):
    aid = ask(outside)["id"]
    monkeypatch.setenv("OUTSIDE_APPROVALS_ENABLED", "false")
    assert outside.owner.post(f"/api/outside/approvals/{aid}/decline", json={}).status_code == 404
    assert outside.owner.get(f"/outside/live/{'a' * 32}").status_code == 404


def test_a_lost_passkey_can_be_removed_with_outside_approvals_off(outside, monkeypatch):
    """A passkey also logs in (docs/PASSKEY-LOGIN-DESIGN.md), so its routes do not follow the outside switch."""
    key = SoftKey()
    sign_in_passkey(outside, key)
    monkeypatch.setenv("OUTSIDE_APPROVALS_ENABLED", "false")
    assert outside.owner.get("/api/passkeys").json()["passkeys"][0]["id"] == key.id
    assert outside.client.delete(f"/api/passkeys/{key.id}").status_code == 401
    assert outside.owner.delete(f"/api/passkeys/{key.id}").json() == {"ok": True}


# ── approve ──

def test_approve_without_a_passkey_is_refused(outside):
    aid = ask(outside)["id"]
    r = outside.owner.post(f"/api/outside/approvals/{aid}/challenge", json={})
    assert r.status_code == 403 and r.json() == {"error": "Add a passkey in Settings first", "code": "no_passkey"}
    r = outside.owner.post(f"/api/outside/approvals/{aid}/approve", json=SoftKey().get("x"))
    assert r.json()["code"] == "no_passkey"
    assert _use(outside, aid).json()["code"] == "pending"


@pytest.mark.parametrize("alg", [-7, -257])
def test_a_valid_assertion_approves_once_and_the_write_runs_once(outside, alg):
    key = SoftKey(alg)
    sign_in_passkey(outside, key)
    aid = ask(outside)["id"]
    ch = _challenge(outside, aid)
    assert ch["rp_id"] == RP_ID and ch["allow_credentials"] == [{"id": key.id, "type": "public-key"}]
    assert ch["user_verification"] == "required" and ch["timeout_ms"] == 120000
    answer = key.get(ch["challenge"])
    r = outside.owner.post(f"/api/outside/approvals/{aid}/approve", json=answer)
    assert r.json() == {"status": "approved"}, r.text
    r = outside.owner.post(f"/api/outside/approvals/{aid}/approve", json=answer)       # replayed
    assert r.status_code == 403 and r.json()["code"] in ("approved", "challenge")
    assert _use(outside, aid).json()["ok"] is True
    assert _use(outside, aid).json()["code"] == "used"
    stored = outside.owner.get("/api/passkeys").json()["passkeys"][0]
    assert stored["last_used"]


def test_decline_needs_only_the_session(outside):
    aid = ask(outside)["id"]
    assert outside.owner.post(f"/api/outside/approvals/{aid}/decline", json={}).json() == {"status": "declined"}
    assert _use(outside, aid).json()["code"] == "denied"
    r = outside.owner.post(f"/api/outside/approvals/{aid}/decline", json={})
    assert r.status_code == 403 and r.json()["code"] == "denied"


@pytest.mark.parametrize("over,code", [
    (dict(flags=UP), "uv"),
    (dict(flags=UV), "uv"),
    (dict(origin="https://evil.test"), "origin"),
    (dict(rp_id="evil.test"), "rp_id"),
    (dict(kind="webauthn.create"), "refused"),
    (dict(cross_origin=True), "origin"),
])
def test_bad_assertions_are_refused_and_nothing_is_approved(outside, over, code):
    key = SoftKey()
    sign_in_passkey(outside, key)
    aid = ask(outside)["id"]
    r = outside.owner.post(f"/api/outside/approvals/{aid}/approve", json=key.get(_challenge(outside, aid)["challenge"], **over))
    assert r.status_code == 403 and r.json()["code"] == code, r.json()
    assert _use(outside, aid).json()["code"] == "pending"


def test_a_challenge_for_another_approval_or_a_forged_signature_is_refused(outside):
    key = SoftKey()
    sign_in_passkey(outside, key)
    a1, a2 = ask(outside)["id"], ask(outside, summary="Another comment")["id"]
    r = outside.owner.post(f"/api/outside/approvals/{a2}/approve", json=key.get(_challenge(outside, a1)["challenge"]))
    assert r.json()["code"] == "challenge"
    answer = key.get(_challenge(outside, a2)["challenge"])
    answer["signature"] = SoftKey().get("x")["signature"]
    assert outside.owner.post(f"/api/outside/approvals/{a2}/approve", json=answer).json()["code"] == "signature"
    other = SoftKey()
    r = outside.owner.post(f"/api/outside/approvals/{a2}/approve", json=other.get(_challenge(outside, a2)["challenge"]))
    assert r.json()["code"] == "unknown_key"
    assert outside.mod.pending_approval(a2)["status"] == "pending"


def test_a_challenge_is_single_use_and_lasts_two_minutes(outside, monkeypatch):
    import time
    key = SoftKey()
    sign_in_passkey(outside, key)
    aid = ask(outside)["id"]
    ch = _challenge(outside, aid)["challenge"]
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + 121)
    r = outside.owner.post(f"/api/outside/approvals/{aid}/approve", json=key.get(ch))
    assert r.json()["code"] == "challenge"
    monkeypatch.setattr(time, "time", lambda: now)
    r = outside.owner.post(f"/api/outside/approvals/{aid}/approve", json=key.get(ch))
    assert r.json()["code"] == "challenge"      # the failed try used it up


def test_sign_count_must_grow_once_above_zero(outside):
    key = SoftKey()
    sign_in_passkey(outside, key)
    a1, a2, a3 = (ask(outside, summary=f"Comment {i}")["id"] for i in range(3))
    assert outside.owner.post(f"/api/outside/approvals/{a1}/approve",
                              json=key.get(_challenge(outside, a1)["challenge"], count=5)).json() == {"status": "approved"}
    r = outside.owner.post(f"/api/outside/approvals/{a2}/approve", json=key.get(_challenge(outside, a2)["challenge"], count=5))
    assert r.json()["code"] == "sign_count"
    r = outside.owner.post(f"/api/outside/approvals/{a3}/approve", json=key.get(_challenge(outside, a3)["challenge"], count=6))
    assert r.json() == {"status": "approved"}


def test_two_zero_counts_are_accepted(outside):
    key = SoftKey()
    sign_in_passkey(outside, key)
    for i in range(2):
        aid = ask(outside, summary=f"Comment {i}")["id"]
        r = outside.owner.post(f"/api/outside/approvals/{aid}/approve", json=key.get(_challenge(outside, aid)["challenge"], count=0))
        assert r.json() == {"status": "approved"}


def test_an_approval_changed_after_the_challenge_is_refused(outside):
    key = SoftKey()
    sign_in_passkey(outside, key)
    aid = ask(outside)["id"]
    ch = _challenge(outside, aid)["challenge"]
    data = json.loads(open(outside.mod.APPROVALS_PATH).read())
    data["approvals"][aid]["digest"] = "f" * 64
    outside.mod._write(outside.mod.APPROVALS_PATH, data)
    r = outside.owner.post(f"/api/outside/approvals/{aid}/approve", json=key.get(ch))
    assert r.json()["code"] == "challenge"
    assert outside.mod.pending_approval(aid)["status"] == "pending"


def test_audit_names_the_credential_and_never_the_sentence(outside, monkeypatch):
    import codec_audit
    lines = []
    monkeypatch.setattr(codec_audit, "log_event", lambda event, source, message="", extra=None, **kw: lines.append((event, extra)))
    key = SoftKey()
    sign_in_passkey(outside, key)
    aid = ask(outside)["id"]
    outside.owner.post(f"/api/outside/approvals/{aid}/approve", json=key.get(_challenge(outside, aid)["challenge"]))
    _use(outside, aid)
    events = [e for e, _ in lines]
    assert events == ["passkey_added", "outside_approval_requested", "outside_approval_approved", "outside_approval_used"]
    assert dict(lines)["outside_approval_approved"]["credential"] == key.id[:16]
    text = json.dumps(lines)
    assert write_body()["summary"] not in text and "Looks good" not in text and outside.key not in text
