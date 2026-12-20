"""The pages of outside approvals and handoffs (docs/GATE-HANDSHAKE-DESIGN.md).

Node runs the plain functions: CodecOutside at the top of static/codec-shell.js (base64url, the WebAuthn options
built from the server's answers, the bodies posted back, what the Inbox cards show, the messages for a missing
passkey, a cancelled prompt or 127.0.0.1), the live viewer's (static/outside-live.js: tap mapping, swipe to
scroll, frames) and Settings' (static/outside-settings.js). The rest checks the wiring: text goes in as text,
no inline script or outside source on the viewer, no emoji, no browser dialog.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SHELL_JS = REPO / "static" / "codec-shell.js"
LIVE_JS = REPO / "static" / "outside-live.js"
SETTINGS_JS = REPO / "static" / "outside-settings.js"
SHELL = SHELL_JS.read_text(encoding="utf-8")
LIVE = LIVE_JS.read_text(encoding="utf-8")
SETTINGS = SETTINGS_JS.read_text(encoding="utf-8")
LIVE_HTML = (REPO / "static" / "outside-live.html").read_text(encoding="utf-8")
DASH = (REPO / "codec_dashboard.html").read_text(encoding="utf-8")

node = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")


def run(expr: str, setup: str = ""):
    script = (f"const O = require({json.dumps(str(SHELL_JS))}), L = require({json.dumps(str(LIVE_JS))}), "
              f"S = require({json.dumps(str(SETTINGS_JS))}); "
              "const hex = (b) => Buffer.from(b).toString('hex'); const buf = (h) => new Uint8Array(Buffer.from(h, 'hex')).buffer; "
              f"{setup} console.log(JSON.stringify({expr}));")
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip())


def _shell_outside() -> str:
    return SHELL[SHELL.index("// ── Outside approvals and handoffs"):SHELL.index("// ── One card for an ask_user question")]


# ── base64url and the WebAuthn options ──────────────────────────────────────

@node
def test_base64url_round_trip_without_padding():
    assert run("[O.bytesToB64u(new Uint8Array([251, 255, 0])), O.bytesToB64u(buf('fbff')), hex(O.b64uToBytes('-_8')), "
               "hex(O.b64uToBytes('AQID')), O.bytesToB64u(new Uint8Array([1,2,3,4,5]).subarray(1, 4))]") \
        == ["-_8A", "-_8", "fbff", "010203", "AgME"]


@node
def test_get_options_from_the_challenge_answer():
    out = run("(() => { const o = O.getOptions({challenge: 'AQID', rp_id: 'localhost', timeout_ms: 90000, user_verification: 'required', "
              "allow_credentials: [{id: '-_8', type: 'public-key'}]}); "
              "return {c: hex(o.challenge), rp: o.rpId, ids: o.allowCredentials.map(c => [c.type, hex(c.id)]), uv: o.userVerification, t: o.timeout}; })()")
    assert out == {"c": "010203", "rp": "localhost", "ids": [["public-key", "fbff"]], "uv": "required", "t": 90000}


@node
def test_create_options_from_the_register_begin_answer():
    out = run("(() => { const o = O.createOptions({challenge: 'AQID', rp: {id: 'codec.example.com', name: 'CODEC'}, "
              "user: {id: 'BAUG', name: 'owner', displayName: 'Owner'}, pub_key_cred_params: [{type: 'public-key', alg: -7}, {type: 'public-key', alg: -257}], "
              "exclude_credentials: [{id: 'AQ', type: 'public-key'}], timeout_ms: 60000}); "
              "return {c: hex(o.challenge), rp: o.rp, uid: hex(o.user.id), un: o.user.name, dn: o.user.displayName, algs: o.pubKeyCredParams.map(p => p.alg), "
              "ex: o.excludeCredentials.map(c => hex(c.id)), sel: o.authenticatorSelection, t: o.timeout}; })()")
    assert out == {"c": "010203", "rp": {"id": "codec.example.com", "name": "CODEC"}, "uid": "040506", "un": "owner", "dn": "Owner",
                   "algs": [-7, -257], "ex": ["01"], "sel": {"userVerification": "required", "residentKey": "preferred"}, "t": 60000}


@node
def test_bodies_posted_back_are_base64url():
    setup = ("const cred = {rawId: buf('fbff'), response: {clientDataJSON: buf('7b7d'), authenticatorData: buf('0102'), signature: buf('3045'), "
             "getAuthenticatorData: () => buf('0a0b'), getPublicKey: () => buf('3059'), getPublicKeyAlgorithm: () => -7}};")
    assert run("O.assertionBody(cred)", setup) == {"credential_id": "-_8", "client_data_json": "e30", "authenticator_data": "AQI",
                                                    "signature": "MEU"}
    assert run("O.registrationBody(cred)", setup) == {"credential_id": "-_8", "client_data_json": "e30", "authenticator_data": "Cgs",
                                                       "public_key": "MFk", "public_key_algorithm": -7}
    msg = run("(() => { try { O.registrationBody({rawId: buf('01'), response: {clientDataJSON: buf('01'), getPublicKey: () => null}}); return ''; } "
              "catch (e) { return e.message; } })()")
    assert "public key" in msg


# ── messages: 127.0.0.1, a cancelled prompt, server refusals ────────────────

@node
def test_passkeys_need_localhost_not_127():
    loc = "({hostname: %s, port: '8090', protocol: 'http:'})"
    at127 = run(f"O.hostProblem({loc % repr('127.0.0.1')}, '/#security')")
    assert "localhost" in at127["text"] and at127["link"] == {"href": "http://localhost:8090/#security", "label": "Open at localhost"}
    assert run(f"O.hostProblem({loc % repr('[::1]')}, '/')")["link"]["href"] == "http://localhost:8090/"
    lan = run(f"O.hostProblem({loc % repr('192.168.1.20')}, '/')")
    assert "not a number" in lan["text"] and "link" not in lan
    assert run(f"[O.hostProblem({loc % repr('localhost')}), O.hostProblem({loc % repr('codec.example.com')})]") == [None, None]


@node
def test_passkey_prompt_refusals_in_plain_words():
    out = run("[O.passkeyError({name: 'NotAllowedError'}, 'approve'), O.passkeyError({name: 'NotAllowedError'}, 'add'), "
              "O.passkeyError({name: 'InvalidStateError'}, 'add'), O.passkeyError({name: 'SecurityError'}, 'approve'), "
              "O.passkeyError(new Error('odd'), 'approve')]")
    assert out[0].startswith("Cancelled") and out[0].endswith("Nothing was approved.")
    assert out[1].endswith("No passkey was added.")
    assert "already has" in out[2] and "localhost" in out[3] and out[4] == "odd Nothing was approved."


@node
def test_server_refusals_and_the_missing_passkey():
    out = run("[O.refusal({code: 'no_passkey'}), O.refusal({message: 'Add a passkey in Settings first', status: 403}), "
              "O.refusal({code: 'expired'}), O.refusal({status: 410}), O.refusal({code: 'used'}), O.refusal({code: 'unknown'}), "
              "O.refusal({code: 'denied'}), O.refusal(new Error('HTTP 500')), O.refusal(null)]")
    assert out[0] == out[1] and out[0]["link"] == {"href": "/#security", "label": "Open Settings"}
    assert "Settings > Security > Passkeys" in out[0]["text"]
    assert "expired" in out[2]["text"] and out[2] == out[3]
    assert [o["text"] for o in out[4:]] == ["This request was already used.", "CODEC no longer knows this request.",
                                            "This request was declined.", "HTTP 500", "Something went wrong. Try again."]


# ── the two Inbox cards ─────────────────────────────────────────────────────

@node
def test_approval_card():
    it = ("{id: 'outside_approval_ab', kind: 'outside_approval', approval_id: 'ab', caller: 'gate', site: 'github', "
          "action: 'comment', asked_by: 'mcp', title: 'gate wants to: post one comment', body: 'post one comment', expires_in: 300}")
    p = run(f"O.cardParts({it})")
    assert p["title"] == "gate wants to: post one comment" and p["text"] == ""  # the sentence is not shown twice
    assert p["meta"] == ["Site: github", "Action: comment", "Asked by: mcp (as the program says; not checked)"]
    assert p["acts"] == [{"act": "outside_approve", "label": "Approve", "primary": True}, {"act": "outside_decline", "label": "Decline"}]
    q = run("O.cardParts({kind: 'outside_approval', caller: 'gate', site: 'x', action: 'y', body: 'send it'})")
    assert q["title"] == "gate wants your approval" and q["text"] == "send it" and len(q["meta"]) == 2
    assert run(f"O.deadline({it}, Date.UTC(2026, 11, 20, 10, 0, 0))") == "2026-12-20T10:05:00.000Z"
    assert run("O.deadline({}, 0)") == ""


@node
def test_handoff_card():
    p = run("O.cardParts({id: 'outside_handoff_h1', kind: 'outside_handoff', handoff_id: 'h 1', caller: 'gate', site: 'pisos', wall: 'captcha', live: true})")
    assert p["title"] == "pisos needs you: a captcha" and p["meta"] == ["Site: pisos"]
    assert p["acts"] == [{"act": "link", "label": "On my phone", "primary": True, "href": "/outside/live/h%201"},
                         {"act": "outside_mac", "label": "At the Mac", "primary": False}]
    q = run("O.cardParts({kind: 'outside_handoff', handoff_id: 'h', site: 'pisos', wall: 'challenge', live: false, title: 'T'})")
    assert q["title"] == "T" and "a bot check" in q["text"]
    assert q["acts"] == [{"act": "outside_mac", "label": "At the Mac", "primary": True}]


def test_shell_draws_the_cards_as_text_and_runs_the_passkey_flow():
    assert "if (it.kind === 'outside_approval' || it.kind === 'outside_handoff') return outsideCard(it);" in SHELL
    assert "} else if (/^outside_/.test(act)) {" in SHELL
    part = _shell_outside()
    assert "innerHTML" not in part and "esc(" not in part
    # challenge, then the browser's passkey, then the assertion: in that order
    flow = part[part.index("function outsideApprove"):]
    order = [flow.index(n) for n in ("OUT.hostProblem(location", "/challenge'", "navigator.credentials.get({ publicKey: OUT.getOptions(a) })",
                                       "/approve', OUT.assertionBody(cred))")]
    assert order == sorted(order)
    assert "'/api/outside/approvals/' + encodeURIComponent(it.approval_id) + '/decline'" in part
    assert "'/api/outside/handoffs/' + encodeURIComponent(it.handoff_id) + '/mac'" in part
    assert "e.code = d && d.code;" in SHELL, "postJSON keeps the {code} of a refusal"
    assert "if (typeof document === 'undefined') return;  // Node loads this file for CodecOutside only" in SHELL


# ── the live viewer ─────────────────────────────────────────────────────────

@node
def test_viewer_plain_functions():
    assert run("[L.handoffId('/outside/live/abc_1-2'), L.handoffId('/outside/live/abc/'), L.handoffId('/outside/live/a.b'), "
               "L.handoffId('/outside/live/'), L.apiUrl('abc', 'frames')]") == ["abc_1-2", "abc", None, None, "/api/outside/live/abc/frames"]
    assert run("[L.frameSrc('/9j/4AAQ=='), L.frameSrc('x\" onerror=1'), L.frameSrc(''), L.frameSrc(null)]") \
        == ["data:image/jpeg;base64,/9j/4AAQ==", None, None, None]


@node
def test_a_tap_is_a_point_of_the_page():
    rect = "{left: 10, top: 100, width: 360, height: 250}"
    assert run(f"[L.tapPoint(10, 100, {rect}), L.tapPoint(370, 350, {rect}), L.tapPoint(190, 225, {rect}), L.tapPoint(100, 160, {rect})]") \
        == [{"x": 0, "y": 0}, {"x": 1, "y": 1}, {"x": 0.5, "y": 0.5}, {"x": 0.25, "y": 0.24}]
    assert run(f"[L.tapPoint(9, 120, {rect}), L.tapPoint(50, 351, {rect}), L.tapPoint(1, 1, {{left: 0, top: 0, width: 0, height: 0}})]") \
        == [None, None, None]


@node
def test_a_swipe_scrolls_the_page_the_other_way():
    # finger up 100 px on a 300 px tall picture of a 900 px page: the page scrolls down 300 px
    assert run("[L.swipeScroll(-100, 300, 900), L.swipeScroll(100, 300, 900), L.swipeScroll(10, 300, 900), "
               "L.swipeScroll(-2000, 300, 900), L.swipeScroll(-50, 0, 0)]") == [300, -300, 0, 2000, 50]


@node
def test_refusals_from_the_live_view():
    assert run("[L.reason('tap outside the page', 400), L.reason('{\"error\": \"gone\"}', 403), L.reason('', 502)]") \
        == ["Not taken: tap outside the page.", "Not taken: gone.", "Not taken (HTTP 502)."]


def test_viewer_page_wiring():
    srcs = re.findall(r"<script\b([^>]*)>(.*?)</script>", LIVE_HTML, re.S)
    assert srcs and all('src="/static/' in attrs and not body.strip() for attrs, body in srcs), "no inline script"
    assert not re.search(r"(?:src|href)=\"(?:https?:)?//", LIVE_HTML), "no outside source"
    for needle in ('data-key="Enter"', 'data-key="Backspace"', 'data-key="Tab"', 'data-key="Escape"', 'maxlength="500"',
                   'id="olDone"', 'id="olQuit"', 'id="olEnded"', 'name="viewport"'):
        assert needle in LIVE_HTML, needle
    assert "new EventSource(apiUrl(S.id, 'frames'))" in LIVE and "if (r.status === 410) { end(TEXT.gone)" in LIVE
    assert "'x-csrf-token'" in LIVE


# ── Settings ────────────────────────────────────────────────────────────────

@node
def test_settings_plain_functions():
    assert run("[S.dayLabel('2026-12-20T09:00:00'), S.dayLabel('', 'never'), S.dayLabel('nope', 'never')]") \
        == ["20 Dec 2026", "never", "never"]
    assert run("S.passkeyNote({added_at: '2026-12-20T09:00:00', last_used: null})") == "Added 20 Dec 2026. Last used never."
    rows = run("S.callerRows({callers: [{name: 'gate', key_file: '~/.gate/codec-caller.key', added_at: '2026-12-20T09:00:00'}], known: ['gate', 'other']})")
    assert rows == [{"name": "gate", "added": True, "note": "Key file ~/.gate/codec-caller.key. Added 20 Dec 2026."},
                    {"name": "other", "added": False, "note": "Not added. Add writes it a key so it can ask you here."}]
    assert run("S.callerRows(null)") == []


def test_settings_wiring():
    for needle in ('data-sub="security"', 'id="panel-security"', 'id="pkList"', 'id="pkAdd"', 'id="connOutside"',
                   '<script src="/static/outside-settings.js"></script>', "security: 1 }",
                   "if (id === 'security' && window.OutsideSettings) OutsideSettings.passkeys();",
                   "if (id === 'connector' && window.OutsideSettings) OutsideSettings.callers();"):
        assert needle in DASH, needle
    assert DASH.index("codec-shell.js") < DASH.index("outside-settings.js"), "CodecOutside comes from the shell"
    for route in ("'/api/passkeys/register/begin'", "'/api/passkeys/register/finish'", "'/api/passkeys/' + encodeURIComponent(p.id)",
                  "'/api/outside/callers'", "'/api/outside/callers/' + encodeURIComponent(name)", "O.createOptions(a)", "O.registrationBody(cred)"):
        assert route in SETTINGS, route
    assert "danger: true" in SETTINGS, "Remove asks first"


# ── for every new page script ───────────────────────────────────────────────

NATIVE = re.compile(r"(?:^|[^.\w])(confirm|alert|prompt)\(")
EMOJI = re.compile("[\U0001F300-\U0001FAFF☀-➿]")


@pytest.mark.parametrize("name", ["live", "settings", "html", "shell"])
def test_text_only_no_emoji_no_browser_dialog(name):
    src = {"live": LIVE, "settings": SETTINGS, "html": LIVE_HTML, "shell": _shell_outside()}[name]
    assert not EMOJI.search(src)
    assert not NATIVE.search(src)
    if name in ("live", "settings"):
        assert "innerHTML" not in src and "eval(" not in src and "new Function" not in src
