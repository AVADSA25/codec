"""Outside approvals: the broker's contract at /api/outside/v1 (docs/GATE-HANDSHAKE-DESIGN.md section 2).

Gate's own fake broker (gate test/fixtures/broker.ts) cases replayed against CODEC, the digest against the
broker's expression, the limits, the caller checks, the stores, the Inbox items and the pushes. Every
store is in tmp_path; nothing here touches ~/.codec or ~/.gate.
"""
from __future__ import annotations

import hashlib
import json
import time

import pytest

import codec_outside as _codec_outside
import codec_portable
from outside_fakes import ask, outside, write_body  # noqa: F401  (fixtures are used by name)
from platform_twins import assert_private, not_on_windows

_REAL_SEND_GMAIL = _codec_outside._send_gmail      # the fixture swaps it for a recorder


def _broker_digest(site, action, params, summary):
    # Bastian kit/gate_daemon.py WriteApprovals.digest, as written there.
    raw = json.dumps([site, action, params, summary], sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()


@pytest.mark.parametrize("params", [{}, {"text": "Café 東京 ✓", "n": 3}, {"b": {"z": [1, {"y": None}], "a": True}, "a": "x"}])
def test_digest_is_the_brokers_byte_for_byte(params):
    import codec_outside
    assert codec_outside.digest("github", "comment", params, "Comment é on issue 3") == \
        _broker_digest("github", "comment", params, "Comment é on issue 3")
    # Fixed vector: a change of encoding, key order or separators fails here.
    assert codec_outside.digest("pisos", "search", {}, "x") == hashlib.sha256(b'["pisos","search",{},"x"]').hexdigest()


def _decide(o, aid, approved=True):
    rec = o.mod.pending_approval(aid)
    o.mod.decide(aid, approved, rec["digest"], "test-credential")


# ── the fake broker's cases ──

def test_health_needs_no_key(outside):
    assert outside.client.get("/api/outside/v1/health").json() == {"ok": True, "sealed": False}


def test_create_answers_201_with_id_expires_and_check(outside):
    before = time.time()
    got = ask(outside)
    assert set(got) == {"id", "expires", "check"} and len(got["id"]) == 32
    body = write_body()
    assert got["check"] == _broker_digest(body["site"], body["action"], body["params"], body["summary"])[:8]
    from datetime import datetime
    expires = datetime.fromisoformat(got["expires"].replace("Z", "+00:00")).timestamp()
    assert before + 590 < expires < time.time() + 610
    assert outside.pushes == ["outside_approval"]


@pytest.mark.parametrize("summary", ["", "two\nlines", "x" * 301, "tab\there", "line sep", 7])
def test_a_bad_sentence_is_invalid(outside, summary):
    r = outside.client.post("/api/outside/v1/approvals", json=write_body(summary=summary), headers=outside.headers)
    assert r.status_code == 403 and r.json()["code"] == "invalid"


@pytest.mark.parametrize("summary", ["Visit evil.example now", "see https://x", "mail me at mailto:a", "go www.site",
                                     "server 10.0.0.1", "open README.md"])
def test_a_sentence_holding_a_link_or_domain_is_invalid(outside, summary):
    r = outside.client.post("/api/outside/v1/approvals", json=write_body(summary=summary), headers=outside.headers)
    assert r.status_code == 403 and r.json()["code"] == "invalid"


@pytest.mark.parametrize("over", [{"site": "Bad Site"}, {"action": "1x"}, {"params": [1]},
                                  {"params": {"t": "x" * 4001}}, {"principal": "a b"}, {"principal": "evil.com"}])
def test_bad_fields_are_invalid(outside, over):
    body = {"principal": "agent", **write_body(**{k: v for k, v in over.items() if k != "principal"})}
    if "principal" in over:
        body["principal"] = over["principal"]
    r = outside.client.post("/api/outside/v1/approvals", json=body, headers=outside.headers)
    assert r.status_code == 403 and r.json()["code"] == "invalid"


def test_status_burn_and_unknown(outside):
    aid = ask(outside)["id"]
    assert outside.client.get(f"/api/outside/v1/approvals/{aid}", headers=outside.headers).json() == \
        {"status": "pending", "used": False}
    assert outside.client.post(f"/api/outside/v1/approvals/{aid}/burn", headers=outside.headers).json() == {"burned": True}
    assert outside.client.post(f"/api/outside/v1/approvals/{aid}/burn", headers=outside.headers).json() == {"burned": False}
    assert outside.client.get(f"/api/outside/v1/approvals/{aid}", headers=outside.headers).json()["used"] is True
    r = outside.client.get(f"/api/outside/v1/approvals/{'0' * 32}", headers=outside.headers)
    assert r.status_code == 403 and r.json()["code"] == "unknown"
    r = outside.client.get("/api/outside/v1/approvals/not-an-id", headers=outside.headers)
    assert r.json()["code"] == "unknown"


def test_use_before_the_tap_answers_the_state(outside):
    aid = ask(outside)["id"]
    r = outside.client.post(f"/api/outside/v1/approvals/{aid}/use", json=write_body(), headers=outside.headers)
    assert r.status_code == 403 and r.json()["code"] == "pending"
    _decide(outside, aid, approved=False)
    r = outside.client.post(f"/api/outside/v1/approvals/{aid}/use", json=write_body(), headers=outside.headers)
    assert r.json()["code"] == "denied"


def test_use_once_after_approval_then_used(outside):
    aid = ask(outside)["id"]
    _decide(outside, aid)
    assert outside.client.get(f"/api/outside/v1/approvals/{aid}", headers=outside.headers).json() == \
        {"status": "approved", "used": False}
    r = outside.client.post(f"/api/outside/v1/approvals/{aid}/use", json=write_body(), headers=outside.headers)
    assert r.status_code == 200 and r.json()["ok"] is True
    r = outside.client.post(f"/api/outside/v1/approvals/{aid}/use", json=write_body(), headers=outside.headers)
    assert r.status_code == 403 and r.json()["code"] == "used"


def test_a_mismatch_burns_the_approval(outside):
    aid = ask(outside)["id"]
    _decide(outside, aid)
    r = outside.client.post(f"/api/outside/v1/approvals/{aid}/use", json=write_body(params={"issue": 4}),
                            headers=outside.headers)
    assert r.status_code == 403 and r.json()["code"] == "mismatch"
    r = outside.client.post(f"/api/outside/v1/approvals/{aid}/use", json=write_body(), headers=outside.headers)
    assert r.json()["code"] == "used"          # the right write is refused too: burned


def test_use_with_an_invalid_body_is_invalid(outside):
    aid = ask(outside)["id"]
    r = outside.client.post(f"/api/outside/v1/approvals/{aid}/use", json=write_body(summary=""), headers=outside.headers)
    assert r.json()["code"] == "invalid"


def test_expiry_and_the_60_second_grace(outside, monkeypatch):
    aid = ask(outside)["id"]
    _decide(outside, aid)
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + 601)
    assert outside.client.get(f"/api/outside/v1/approvals/{aid}", headers=outside.headers).json()["status"] == "expired"
    r = outside.client.post(f"/api/outside/v1/approvals/{aid}/use", json=write_body(), headers=outside.headers)
    assert r.json()["code"] == "expired"
    monkeypatch.setattr(time, "time", lambda: now + 700)
    r = outside.client.get(f"/api/outside/v1/approvals/{aid}", headers=outside.headers)
    assert r.json()["code"] == "unknown"       # swept after the grace


def test_another_callers_approval_does_not_exist(outside):
    aid = ask(outside)["id"]
    data = json.loads(open(outside.mod.APPROVALS_PATH).read())
    data["approvals"][aid]["caller"] = "someone_else"
    with open(outside.mod.APPROVALS_PATH, "w") as f:
        json.dump(data, f)
    for r in (outside.client.get(f"/api/outside/v1/approvals/{aid}", headers=outside.headers),
              outside.client.post(f"/api/outside/v1/approvals/{aid}/use", json=write_body(), headers=outside.headers),
              outside.client.post(f"/api/outside/v1/approvals/{aid}/burn", headers=outside.headers)):
        assert r.json()["code"] == "unknown"


def test_rate_limits_10_per_caller_an_hour(outside):
    for i in range(10):
        ask(outside, summary=f"Comment number {i}")
    r = outside.client.post("/api/outside/v1/approvals", json=write_body(), headers=outside.headers)
    assert r.status_code == 403 and r.json()["code"] == "rate"


def test_twenty_an_hour_overall(outside):
    data = json.loads(open(outside.mod.CALLERS_PATH).read())
    now = time.time()
    store = {"approvals": {}, "asked": [["other", now - 10]] * 20}
    with open(outside.mod.APPROVALS_PATH, "w") as f:
        json.dump(store, f)
    assert data["callers"]["gate"]
    r = outside.client.post("/api/outside/v1/approvals", json=write_body(), headers=outside.headers)
    assert r.json()["code"] == "rate"


# ── the caller checks ──

def test_wrong_or_missing_key_is_refused(outside):
    for headers in ({}, {"x-gate-key": "nope"}, {"x-caller-key": "0" * 64}):
        r = outside.client.post("/api/outside/v1/approvals", json=write_body(), headers=headers)
        assert r.status_code == 403 and r.json()["code"] == "refused"
    assert outside.client.post("/api/outside/v1/approvals", json=write_body(),
                               headers={"x-caller-key": outside.key}).status_code == 201


def test_an_origin_header_is_refused_on_every_caller_route(outside):
    h = {**outside.headers, "origin": "http://localhost:8090"}
    for method, path in (("get", "/api/outside/v1/health"), ("post", "/api/outside/v1/approvals"),
                         ("post", "/api/outside/v1/notify"), ("post", "/api/outside/v1/mail")):
        r = getattr(outside.client, method)(path, headers=h)
        assert r.status_code == 403 and r.json()["code"] == "refused"


def test_a_request_that_is_not_from_this_mac_is_refused(outside):
    for h in ({"x-forwarded-for": "1.2.3.4"}, {"cf-connecting-ip": "1.2.3.4"}):
        r = outside.client.post("/api/outside/v1/approvals", json=write_body(), headers={**outside.headers, **h})
        assert r.status_code == 403 and r.json()["code"] == "refused"


def test_a_caller_key_opens_no_owner_route(outside):
    import routes._shared as shared
    from fastapi.testclient import TestClient
    aid = ask(outside)["id"]
    anon = TestClient(outside.app)
    for path in (f"/api/outside/approvals/{aid}/decline", f"/api/outside/approvals/{aid}/challenge",
                 "/api/passkeys/register/begin"):
        assert anon.post(path, json={}, headers=outside.headers).status_code == 401
    assert anon.get("/api/outside/callers", headers=outside.headers).status_code == 401
    src = open(shared.__file__.replace("routes/_shared.py", "codec_dashboard.py")).read()
    assert "x-gate-key" not in src and "x-caller-key" not in src        # the middleware never reads a caller key


def test_kill_switch_answers_503_unavailable(outside, monkeypatch):
    monkeypatch.setenv("OUTSIDE_APPROVALS_ENABLED", "false")
    r = outside.client.get("/api/outside/v1/health")
    assert r.status_code == 503 and r.json()["code"] == "unavailable"
    r = outside.client.post("/api/outside/v1/approvals", json=write_body(), headers=outside.headers)
    assert r.status_code == 503 and r.json()["code"] == "unavailable"
    assert outside.mod.inbox_items() == []


# ── stores ──

def test_stores_are_0600_and_hold_no_params(outside):
    aid = ask(outside)["id"]
    for path in (outside.mod.APPROVALS_PATH, outside.mod.CALLERS_PATH):
        assert_private(path)
    raw = open(outside.mod.APPROVALS_PATH).read()
    assert aid in raw and "Looks good" not in json.dumps(json.loads(raw)["approvals"][aid].get("params", ""))
    assert '"params"' not in raw


def test_the_store_keeps_the_newest_200(outside, monkeypatch):
    import codec_outside
    now = time.time()
    recs = {f"{i:032x}": {"caller": "gate", "created": now - i, "expires": now + 500, "status": "pending",
                          "digest": "0" * 64, "used": False} for i in range(250)}
    with open(codec_outside.APPROVALS_PATH, "w") as f:
        json.dump({"approvals": recs}, f)
    ask(outside)
    kept = json.loads(open(codec_outside.APPROVALS_PATH).read())["approvals"]
    assert len(kept) == 200 and f"{249:032x}" not in kept


_no_callers = not_on_windows("Gate is a Mac program, so no caller can be added there: test_nothing_outside_can_be_added "
                             "in tests/test_win_rest.py")


@_no_callers
def test_add_caller_writes_the_key_file_0600_and_keeps_only_the_hash(outside):
    path = outside.mod.add_caller("gate")
    assert path == outside.settings["key_file"]
    key = open(path).read().strip()
    assert len(key) == 64
    assert_private(path)
    raw = open(outside.mod.CALLERS_PATH).read()
    assert key not in raw and hashlib.sha256(key.encode()).hexdigest() in raw
    assert outside.mod.caller_for_key(key) == "gate" and outside.mod.caller_for_key(outside.key) is None
    with pytest.raises(outside.mod.Refused):
        outside.mod.add_caller("stranger")


@_no_callers
def test_callers_routes(outside):
    r = outside.owner.post("/api/outside/callers", json={"name": "gate"})
    assert r.json() == {"ok": True, "key_file": outside.settings["key_file"]}
    got = outside.owner.get("/api/outside/callers").json()
    assert got["known"] == ([] if codec_portable.WINDOWS else ["gate"]) and [c["name"] for c in got["callers"]] == ["gate"]
    assert outside.owner.post("/api/outside/callers", json={"name": "other"}).status_code == 400
    assert outside.owner.delete("/api/outside/callers/gate").json() == {"ok": True}
    assert outside.owner.delete("/api/outside/callers/gate").status_code == 404


# ── Inbox and push ──

def test_inbox_lists_the_approval_without_params(outside):
    import routes.inbox as ri
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    aid = ask(outside)["id"]
    app = FastAPI()
    app.include_router(ri.router)
    got = TestClient(app).get("/api/inbox").json()
    item = next(i for i in got["items"] if i["kind"] == "outside_approval")
    assert item["id"] == f"outside_approval_{aid}" and item["approval_id"] == aid and item["group"] == "needs_you"
    assert item["title"] == "gate wants to: " + write_body()["summary"] and item["body"] == write_body()["summary"]
    assert item["site"] == "github" and item["action"] == "comment" and item["asked_by"] == "claude-code"
    assert 590 <= item["expires_in"] <= 600 and got["counts"]["needs_you"] >= 1
    assert "Looks good" not in json.dumps(item).replace(write_body()["summary"], "")
    _decide(outside, aid)
    assert not [i for i in TestClient(app).get("/api/inbox").json()["items"] if i["kind"] == "outside_approval"]


def test_pushes_carry_no_site_or_sentence():
    import codec_push
    for kind in ("outside_approval", "outside_handoff", "passkey_changed"):
        _switch, title, body, url, _ttl, _urgency = codec_push.KINDS[kind]
        for word in ("github", "pisos", "gate", "comment"):
            assert word not in (title + body + url).lower()
    assert codec_push.KINDS["outside_approval"][0] == codec_push.KINDS["outside_handoff"][0] == "approvals"
    assert codec_push.KINDS["passkey_changed"][0] is None


# ── mail ──

def test_mail_goes_only_to_the_set_address_five_a_day(outside, tmp_path, monkeypatch):
    from outside_fakes import write_config
    r = outside.client.post("/api/outside/v1/mail", json={"subject": "Job done", "text": "All fine"}, headers=outside.headers)
    assert r.status_code == 403 and r.json()["code"] == "refused" and not outside.mails
    write_config(tmp_path, monkeypatch, mail_to="owner@example.org")
    for _ in range(5):
        r = outside.client.post("/api/outside/v1/mail", json={"subject": "Job done", "text": "All fine"},
                                headers=outside.headers)
        assert r.json() == {"ok": True}
    assert outside.mails == [("owner@example.org", "Job done", "All fine")] * 5
    r = outside.client.post("/api/outside/v1/mail", json={"subject": "Job done", "text": "All fine"}, headers=outside.headers)
    assert r.json()["code"] == "rate"
    for bad in ({"subject": "", "text": "x"}, {"subject": "a\nb", "text": "x"}, {"subject": "s" * 201, "text": "x"},
                {"subject": "s", "text": "x" * 20001}, {"subject": "s"}):
        r = outside.client.post("/api/outside/v1/mail", json=bad, headers=outside.headers)
        assert r.status_code == 400 and r.json()["code"] == "invalid"      # as Gate's fake broker answers it


def test_mail_refused_when_the_gmail_skill_is_off(monkeypatch):
    import codec_dispatch
    import codec_outside
    monkeypatch.setattr(codec_dispatch, "feature_module", lambda name: None)
    with pytest.raises(codec_outside.Refused) as exc:
        _REAL_SEND_GMAIL("owner@example.org", "s", "t")
    assert exc.value.code == "refused"
