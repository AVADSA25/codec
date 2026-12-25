"""Log in with a passkey (docs/PASSKEY-LOGIN-DESIGN.md).

Software passkeys (outside_fakes.SoftKey) against the real app: what logs in, what is refused, the limits for
visitors without a session, the switch, two-step login, and the wiring of the login page.
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from outside_fakes import ORIGIN, UP, UV, SoftKey, ask, outside, sign_in_passkey  # noqa: F401

import codec_config
import codec_dashboard
import codec_passkeys
import routes._shared as shared
import routes.auth as auth

REPO = Path(__file__).resolve().parent.parent
PIN = "4821"
REFUSED = {"authenticated": False, "error": "That passkey was not accepted. Use your PIN."}
VISITOR = {"cf-connecting-ip": "203.0.113.9"}
BEGIN, FINISH = "/api/auth/passkey/begin", "/api/auth/passkey/finish"


@pytest.fixture
def site(outside, monkeypatch):  # noqa: F811
    """The whole app with PIN login on, one stored passkey, and the audit lines recorded."""
    pin_hash = hashlib.sha256(PIN.encode()).hexdigest()
    monkeypatch.setattr(codec_config, "get_dashboard_token", lambda: "")
    for mod in (codec_dashboard, shared):
        monkeypatch.setattr(mod, "AUTH_ENABLED", True)
    for mod in (shared, auth):
        monkeypatch.setattr(mod, "AUTH_PIN_HASH", pin_hash)
        monkeypatch.setattr(mod, "_save_sessions", lambda: None)
    monkeypatch.setattr(auth, "_upgrade_pin_hash", lambda pin: None)
    monkeypatch.setattr(auth, "_is_auth_compiled", lambda: False)
    monkeypatch.setattr(auth, "log_event", lambda *a, **k: None)
    monkeypatch.setattr(auth, "_pin_attempts", {})
    monkeypatch.setattr(auth, "_passkey_requests", {})
    monkeypatch.setattr(auth, "_passkey_fail_lines", [])
    monkeypatch.setattr(codec_passkeys, "_login_used", {})
    lines: list = []
    monkeypatch.setattr(auth, "_audit_event", lambda event, **k: lines.append((event, k)))
    before = set(shared._auth_sessions)
    key = SoftKey()
    sign_in_passkey(outside, key)
    yield SimpleNamespace(o=outside, key=key, lines=lines, new=lambda: TestClient(codec_dashboard.app, client=("127.0.0.1", 5000)),
                          cfg=Path(codec_config.CONFIG_PATH))
    for token in set(shared._auth_sessions) - before:
        shared._auth_sessions.pop(token, None)


def begin(client, **headers) -> str:
    r = client.post(BEGIN, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["challenge"]


def refused(site, r, reason) -> None:
    assert r.status_code == 403 and r.json() == REFUSED, r.text
    assert "set-cookie" not in r.headers
    assert site.lines[-1][0] == "auth_failed" and site.lines[-1][1]["error"] == reason
    assert site.lines[-1][1]["method"] == "passkey"


# ── logging in ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("alg", [-7, -257])
def test_a_passkey_logs_in_and_opens_a_protected_route(site, alg):
    key = SoftKey(alg)
    sign_in_passkey(site.o, key)
    client = site.new()
    assert client.get("/api/status").status_code == 401
    r = client.post(FINISH, json=key.get(begin(client)))
    assert r.json() == {"authenticated": True, "method": "passkey", "expires_hours": auth.AUTH_SESSION_HOURS}
    cookies = {h.split("=", 1)[0]: h for h in r.headers.get_list("set-cookie")}
    assert "HttpOnly" in cookies["codec_session"] and "HttpOnly" not in cookies["codec_csrf"]
    assert client.get("/api/status").status_code == 200
    assert site.lines[-1] == ("auth_success", {"method": "passkey", "credential": key.id[:16], "ip": "127.0.0.1"})


def test_begin_and_check_name_no_passkey(site):
    client = site.new()
    got = client.post(BEGIN).json()
    assert got["allow_credentials"] == [] and got["rp_id"] == "testserver" and got["user_verification"] == "required"
    check = client.get("/api/auth/check").json()
    assert check["passkey_login"] is True and check["passkey_available"] is True
    assert site.key.id not in json.dumps([got, check])


def test_available_only_at_an_address_that_has_a_passkey(site):
    client = site.new()
    assert client.get("/api/auth/check", headers={"host": "localhost:8090"}).json()["passkey_available"] is False
    assert client.get("/api/auth/check", headers={"host": "127.0.0.1:8090"}).json()["passkey_available"] is False
    assert client.post(BEGIN, headers={"host": "127.0.0.1:8090"}).status_code == 400
    site.o.owner.delete(f"/api/passkeys/{site.key.id}")
    assert client.get("/api/auth/check").json()["passkey_available"] is False


# ── refusals: all read the same, none sets a cookie ─────────────────────────

@pytest.mark.parametrize("over,reason", [
    (dict(origin="https://evil.test"), "origin"),
    (dict(cross_origin=True), "origin"),
    (dict(rp_id="evil.test"), "rp_id"),
    (dict(flags=UP), "uv"),
    (dict(flags=UV), "uv"),
    (dict(kind="webauthn.create"), "refused"),
])
def test_a_bad_answer_is_refused_and_uses_up_its_challenge(site, over, reason):
    client = site.new()
    ch = begin(client)
    refused(site, client.post(FINISH, json=site.key.get(ch, **over)), reason)
    refused(site, client.post(FINISH, json=site.key.get(ch)), "challenge")


def test_reused_forged_and_expired_challenges_are_refused(site, monkeypatch):
    client = site.new()
    ch = begin(client)
    assert client.post(FINISH, json=site.key.get(ch)).json()["authenticated"] is True
    client.cookies.clear()
    refused(site, client.post(FINISH, json=site.key.get(ch)), "challenge")
    raw = bytearray(codec_passkeys.unb64u(begin(client)))
    for i in (0, 7, 8, 23, 24, 55):       # expiry, random part, signature
        bad = bytearray(raw)
        bad[i] ^= 1
        refused(site, client.post(FINISH, json=site.key.get(codec_passkeys.b64u(bytes(bad)))), "challenge")
    for ch in ("", "x", "AAAA", None, codec_passkeys.b64u(bytes(raw) + b"0")):
        refused(site, client.post(FINISH, json=site.key.get(ch)), "challenge")
    ch, now = codec_passkeys.b64u(bytes(raw)), time.time()
    monkeypatch.setattr(codec_passkeys.time, "time", lambda: now + 121)
    refused(site, client.post(FINISH, json=site.key.get(ch)), "challenge")


def test_a_challenge_serves_its_own_address_and_process_only(site, monkeypatch):
    client = site.new()
    ch = begin(client, host="localhost:8090")
    refused(site, client.post(FINISH, json=site.key.get(ch)), "challenge")
    ch = begin(client)
    monkeypatch.setattr(codec_passkeys, "_login_key", b"k" * 32)       # a restarted dashboard
    refused(site, client.post(FINISH, json=site.key.get(ch)), "challenge")


def test_login_and_approval_answers_do_not_swap(site):
    aid = ask(site.o)["id"]
    ch = site.o.owner.post(f"/api/outside/approvals/{aid}/challenge", json={}).json()["challenge"]
    client = site.new()
    refused(site, client.post(FINISH, json=site.key.get(ch)), "challenge")
    r = site.o.owner.post(f"/api/outside/approvals/{aid}/approve", json=site.key.get(begin(client)))
    assert r.status_code == 403 and r.json()["code"] == "challenge"
    assert site.o.mod.pending_approval(aid)["status"] == "pending"


def test_unknown_removed_and_foreign_passkeys_are_refused(site):
    client = site.new()
    refused(site, client.post(FINISH, json=SoftKey().get(begin(client))), "unknown_key")
    assert codec_passkeys._login_used == {}, "a stranger leaves nothing behind"
    ch = begin(client, host="localhost:8090")                         # the key belongs to testserver
    r = client.post(FINISH, json=site.key.get(ch, origin="http://localhost:8090", rp_id="localhost"),
                    headers={"host": "localhost:8090"})
    refused(site, r, "no_passkey")
    sign_in_passkey(site.o, SoftKey())
    assert site.o.owner.delete(f"/api/passkeys/{site.key.id}").status_code == 200
    refused(site, client.post(FINISH, json=site.key.get(begin(client))), "unknown_key")


def test_counter_going_back_and_a_forged_signature_are_refused(site):
    client = site.new()
    assert client.post(FINISH, json=site.key.get(begin(client), count=5)).json()["authenticated"] is True
    client.cookies.clear()
    refused(site, client.post(FINISH, json=site.key.get(begin(client), count=5)), "sign_count")
    answer = site.key.get(begin(client), count=9)
    answer["signature"] = SoftKey().get("x")["signature"]
    refused(site, client.post(FINISH, json=answer), "signature")


@pytest.mark.parametrize("body", [b"", b"[]", b"{}", b"not json", b"[" * 20000, b"x" * (32 * 1024 + 1)])
def test_rubbish_is_refused(site, body):
    r = site.new().post(FINISH, content=body)
    assert r.status_code == 403 and r.json() == REFUSED


# ── limits for visitors ─────────────────────────────────────────────────────

def test_twenty_requests_per_visitor_in_ten_minutes(site, monkeypatch):
    client = site.new()
    for i in range(20):
        r = client.post(BEGIN if i % 2 else FINISH, headers=VISITOR, json={})
        assert r.status_code != 429
    assert client.post(BEGIN, headers=VISITOR).status_code == 429
    assert client.post(FINISH, headers=VISITOR, json={}).status_code == 429
    assert client.post(BEGIN).status_code == 200                      # another visitor
    now = time.time()
    monkeypatch.setattr(auth.time, "time", lambda: now + 601)
    assert client.post(BEGIN, headers=VISITOR).status_code == 200


def test_strangers_cannot_push_out_open_challenges_or_grow_the_table(site, monkeypatch):
    monkeypatch.setattr(auth, "_PASSKEY_MAX_VISITORS", 50)
    aid = ask(site.o)["id"]
    approval = site.o.owner.post(f"/api/outside/approvals/{aid}/challenge", json={}).json()["challenge"]
    client = site.new()
    login = begin(client)
    for i in range(200):
        begin(client, **{"cf-connecting-ip": f"198.51.100.{i}"})
    assert len(auth._passkey_requests) == 50 and len(codec_passkeys._challenges) == 1
    assert client.post(FINISH, json=site.key.get(login)).json()["authenticated"] is True
    r = site.o.owner.post(f"/api/outside/approvals/{aid}/approve", json=site.key.get(approval))
    assert r.json() == {"status": "approved"}


def test_passkeys_and_the_pin_lock_do_not_touch_each_other(site, monkeypatch):
    client = site.new()
    for i in range(40):
        client.post(FINISH, json={}, headers={"cf-connecting-ip": f"198.51.100.{i}"})
    assert auth._global_fails == [] and auth._pin_attempts == {}
    assert len([1 for event, _ in site.lines if event == "auth_failed"]) == 30, "at most 30 audit lines an hour"
    monkeypatch.setattr(auth, "_global_fails", [time.time()] * 30)
    assert client.post("/api/auth/pin", json={"pin": PIN}).status_code == 429
    assert client.post(FINISH, json=site.key.get(begin(client))).json()["authenticated"] is True


# ── the switch, two-step login, removing a passkey ──────────────────────────

@pytest.mark.parametrize("text", ['{"auth_passkey_login": false}', '{"auth_passkey_login": "no"}', "{damaged", "[]", None])
def test_switched_off_or_unreadable_config_means_no_passkey_login(site, text):
    client = site.new()
    ch = begin(client)
    site.cfg.unlink() if text is None else site.cfg.write_text(text)
    assert client.post(BEGIN).status_code == 404
    assert client.post(FINISH, json=site.key.get(ch)).status_code == 404
    check = client.get("/api/auth/check").json()
    assert check["passkey_login"] is False and check["passkey_available"] is False and check["pin_available"] is True


def test_approvals_still_work_with_passkey_login_off(site):
    site.cfg.write_text(json.dumps({**json.loads(site.cfg.read_text()), "auth_passkey_login": False}))
    aid = ask(site.o)["id"]
    ch = site.o.owner.post(f"/api/outside/approvals/{aid}/challenge", json={}).json()["challenge"]
    assert site.o.owner.post(f"/api/outside/approvals/{aid}/approve", json=site.key.get(ch)).json() == {"status": "approved"}


def test_two_step_login_still_asks_for_the_code(site, monkeypatch):
    monkeypatch.setattr(shared, "_is_totp_enabled", lambda: True)
    client = site.new()
    assert client.post(FINISH, json=site.key.get(begin(client))).json()["authenticated"] is True
    assert client.get("/api/status").status_code == 401
    shared._auth_sessions[client.cookies["codec_session"]]["totp_verified"] = True
    assert client.get("/api/status").status_code == 200


# ── the login page and the shared helpers ───────────────────────────────────

PAGE = (REPO / "codec_auth.html").read_text(encoding="utf-8")
SHELL_JS = REPO / "static" / "codec-shell.js"


def test_login_page_wiring():
    tag = re.search(r'<script src="/static/codec-shell\.js\?v=[0-9a-f]{8}" data-helpers-only></script>', PAGE)
    assert tag and tag.start() < PAGE.index("checkAvailability();")
    assert '<div id="passkeySection" style="display:none">' in PAGE and '<div id="passkeySetupLink" style="display:none' in PAGE
    assert PAGE.index('id="passkeySection"') < PAGE.index('id="touchidSection"') < PAGE.index('id="pinSection"')
    assert 'href="/auth?redirect=%2F%23security"' in PAGE
    flow = PAGE[PAGE.index("async function passkeyLogin()"):]
    order = [flow.index(n) for n in (f"'{BEGIN}'", "navigator.credentials.get({publicKey: O.getOptions(data)})", f"'{FINISH}'",
                                     "O.assertionBody(cred)", "onSuccess(data)")]
    assert order == sorted(order)
    totp = PAGE[PAGE.index("function showTotpVerify()"):PAGE.index("// ── Verify TOTP code ──")]
    assert "'passkeySection'" in totp and "'passkeySetupLink'" in totp


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_helpers_only_draws_no_shell_and_login_wording():
    script = f"""
      const src = require('fs').readFileSync({json.dumps(str(SHELL_JS))}, 'utf8');
      const drawn = [];
      const document = new Proxy({{ currentScript: {{ dataset: {{ helpersOnly: '' }} }} }},
        {{ get(t, k) {{ if (k in t) return t[k]; drawn.push(String(k)); return () => null; }} }});
      const win = {{}};
      new Function('document', 'module', src).call(win, document, undefined);
      const say = (name) => win.CodecOutside.passkeyError({{ name }}, 'login');
      console.log(JSON.stringify({{ drawn, api: Object.keys(win), none: say('NotAllowedError'), other: say('SecurityError') }}));"""
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout)
    assert got["drawn"] == [] and got["api"] == ["CodecOutside"]
    assert got["none"] == "Cancelled, or this device has no CODEC passkey yet. Use your PIN, then set up this device."
    assert got["other"].endswith("Use your PIN.") and "approved" not in got["other"]
