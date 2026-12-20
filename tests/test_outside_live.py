"""Handoffs and the live view proxied inside CODEC (docs/GATE-HANDSHAKE-DESIGN.md sections 4 and 5).

A small fake of Gate's live view (src/liveview.ts rules: Host must be its own host:port, a one-time phone
token traded for a `gate_live` cookie on Path=/h/<id>, x-gate-live and Origin on posts, 410 once settled)
runs on a free loopback port, never 8788 or a live CODEC port.
"""
from __future__ import annotations

import json
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

from outside_fakes import outside, write_config  # noqa: F401  (fixtures are used by name)


class FakeLive:
    def __init__(self):
        self.hid = secrets.token_hex(16)
        self.phone, self.mac = secrets.token_hex(16), secrets.token_hex(16)
        self.cookie = secrets.token_hex(16)
        self.used = False
        self.settled = False
        self.posts: list = []
        self.seen_hosts: list = []
        live = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, body=b"", headers=()):
                self.send_response(code)
                for k, v in headers:
                    self.send_header(k, v)
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _gate(self):
                live.seen_hosts.append(self.headers.get("host"))
                if self.headers.get("host") != f"127.0.0.1:{live.port}":
                    self._send(421)
                    return None
                u = urlsplit(self.path)
                return u.path, parse_qs(u.query).get("t", [""])[0]

            def _session(self):
                return f"gate_live={live.cookie}" in (self.headers.get("cookie") or "")

            def do_GET(self):  # noqa: N802
                got = self._gate()
                if got is None:
                    return
                path, token = got
                base = f"/h/{live.hid}"
                if live.settled:
                    return self._send(410)
                if path == base:
                    if live.used or token != live.phone:
                        return self._send(410 if live.used else 403)
                    live.used = True
                    return self._send(200, b"<html>viewer</html>", [
                        ("set-cookie", f"gate_live={live.cookie}; Path={base}; HttpOnly; SameSite=Strict; Max-Age=900")])
                if path == base + "/mac":
                    if live.used or token != live.mac:
                        return self._send(410)
                    live.used = True
                    return self._send(200, b"ok")
                if path == base + "/frames":
                    if not self._session():
                        return self._send(403)
                    self.send_response(200)
                    self.send_header("content-type", "text/event-stream")
                    self.end_headers()
                    for frame in (b"QUFB", b"QkJC"):
                        self.wfile.write(b"data: " + frame + b"\n\n")
                        self.wfile.flush()
                    return
                self._send(404)

            def do_POST(self):  # noqa: N802
                got = self._gate()
                if got is None:
                    return
                path, _token = got
                n = int(self.headers.get("content-length") or 0)
                body = self.rfile.read(n)
                if live.settled:
                    return self._send(410)
                if self.headers.get("x-gate-live") != "1" or self.headers.get("origin") not in (None, live.origin):
                    return self._send(403)
                if not self._session():
                    return self._send(403)
                action = path.rsplit("/", 1)[1]
                live.posts.append((action, json.loads(body or b"{}")))
                if action in ("done", "abandon"):
                    live.settled = True
                self._send(204)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.server.server_address[1]
        self.origin = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def notice(self, **over):
        body = {"kind": "handoff", "site": "testsite", "wall": "captcha", "host": "captcha.example.test",
                "links": {"phone": f"{self.origin}/h/{self.hid}?t={self.phone}",
                          "mac": f"{self.origin}/h/{self.hid}/mac?t={self.mac}"}, "expires_in_s": 600}
        body.update(over)
        return body


@pytest.fixture
def live(outside, tmp_path, monkeypatch):
    fake = FakeLive()
    assert fake.port not in (8083, 8084, 8085, 8086, 8087, 8090, 8091, 8788)
    write_config(tmp_path, monkeypatch, live_origin=fake.origin)
    yield fake
    fake.server.shutdown()
    fake.server.server_close()


def _notify(o, body):
    return o.client.post("/api/outside/v1/notify", json=body, headers=o.headers)


def _inbox(o):
    return [i for i in o.mod.inbox_items() if i["kind"] == "outside_handoff"]


def test_notice_opens_a_card_without_links(outside, live):
    r = _notify(outside, live.notice())
    assert r.json() == {"ok": True, "telegram": True} and outside.pushes == ["outside_handoff"]
    (item,) = _inbox(outside)
    assert item["id"] == f"outside_handoff_{live.hid}" and item["handoff_id"] == live.hid and item["live"] is True
    assert item["title"] == "testsite needs you: captcha" and item["wall"] == "captcha" and 590 <= item["expires_in"] <= 600
    assert live.phone not in json.dumps(item) and live.mac not in json.dumps(item)


@pytest.mark.parametrize("over", [
    {"kind": "other"}, {"wall": "payment"}, {"site": "Bad"}, {"host": "-x"}, {"expires_in_s": 59}, {"expires_in_s": 901},
    {"links": {"phone": "http://elsewhere.test/h/" + "a" * 32 + "?t=" + "b" * 32, "mac": None}},
    {"links": {"other": None}},
])
def test_bad_notices_are_invalid(outside, live, over):
    r = _notify(outside, live.notice(**over))
    assert r.status_code == 403 and r.json()["code"] == "invalid"
    assert not _inbox(outside)


def test_links_must_carry_the_same_id(outside, live):
    body = live.notice()
    body["links"]["mac"] = f"{live.origin}/h/{'c' * 32}/mac?t={live.mac}"
    assert _notify(outside, body).json()["code"] == "invalid"


def test_a_notice_without_links_has_no_live_view(outside, live):
    r = _notify(outside, live.notice(links={"phone": None, "mac": None}))
    assert r.json()["ok"] is True
    (item,) = _inbox(outside)
    assert item["live"] is False


def test_notice_rate_limits(outside, live):
    for _ in range(6):
        assert _notify(outside, FakeLive.notice(live, links={"phone": None, "mac": None})).json()["ok"]
    assert _notify(outside, live.notice(links={"phone": None, "mac": None})).json()["code"] == "rate"


def test_phone_view_trades_the_token_streams_frames_and_posts(outside, live):
    _notify(outside, live.notice())
    with outside.owner.stream("GET", f"/api/outside/live/{live.hid}/frames") as r:
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
        text = b"".join(r.iter_raw()).decode()
    assert text == "data: QUFB\n\ndata: QkJC\n\n"
    assert set(live.seen_hosts) == {f"127.0.0.1:{live.port}"}
    r = outside.owner.post(f"/api/outside/live/{live.hid}/tap", json={"x": 0.5, "y": 0.25})
    assert r.status_code == 204
    r = outside.owner.post(f"/api/outside/live/{live.hid}/type", json={"text": "abc"})
    assert r.status_code == 204
    assert live.posts == [("tap", {"x": 0.5, "y": 0.25}), ("type", {"text": "abc"})]
    # the phone link is used: At the Mac is refused, the card stays until done
    assert outside.owner.post(f"/api/outside/handoffs/{live.hid}/mac", json={}).status_code == 410
    assert _inbox(outside)
    assert outside.owner.post(f"/api/outside/live/{live.hid}/done", json={}).status_code == 204
    assert not _inbox(outside)
    r = outside.owner.post(f"/api/outside/live/{live.hid}/tap", json={"x": 0, "y": 0})
    assert r.status_code == 410 and r.json()["code"] == "expired"
    assert outside.owner.get(f"/api/outside/live/{live.hid}/frames").status_code == 410


def test_the_live_view_answering_410_closes_the_card(outside, live):
    _notify(outside, live.notice())
    outside.owner.post(f"/api/outside/live/{live.hid}/tap", json={"x": 0.1, "y": 0.1})
    live.settled = True
    r = outside.owner.post(f"/api/outside/live/{live.hid}/tap", json={"x": 0.1, "y": 0.1})
    assert r.status_code == 410
    assert not _inbox(outside)


def test_at_the_mac_calls_the_mac_link_and_ends_both(outside, live):
    _notify(outside, live.notice())
    assert outside.owner.post(f"/api/outside/handoffs/{live.hid}/mac", json={}).json() == {"ok": True}
    assert live.used and not _inbox(outside)
    r = outside.owner.post(f"/api/outside/live/{live.hid}/tap", json={"x": 0, "y": 0})
    assert r.status_code == 410
    raw = open(outside.mod.HANDOFFS_PATH).read()
    assert live.phone not in raw and live.mac not in raw        # a used link is not kept


def test_posts_refuse_unknown_actions_and_big_bodies(outside, live):
    _notify(outside, live.notice())
    assert outside.owner.post(f"/api/outside/live/{live.hid}/navigate", json={}).status_code == 404
    r = outside.owner.post(f"/api/outside/live/{live.hid}/type", json={"text": "x" * 5000})
    assert r.status_code == 400 and r.json()["code"] == "invalid"
    assert not live.posts and not live.used


def test_only_the_set_origin_and_only_open_handoffs(outside, live, tmp_path, monkeypatch):
    _notify(outside, live.notice())
    write_config(tmp_path, monkeypatch, live_origin="http://127.0.0.1:9")    # the setting moved: links no longer match
    r = outside.owner.post(f"/api/outside/live/{live.hid}/tap", json={"x": 0, "y": 0})
    assert r.status_code == 410 and not live.seen_hosts
    r = outside.owner.post(f"/api/outside/live/{'d' * 32}/tap", json={"x": 0, "y": 0})
    assert r.status_code == 410


def test_handoff_expires_with_its_notice(outside, live, monkeypatch):
    import time
    _notify(outside, live.notice(expires_in_s=60))
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + 61)
    assert not _inbox(outside)
    assert outside.owner.post(f"/api/outside/live/{live.hid}/tap", json={"x": 0, "y": 0}).status_code == 410


def test_the_live_page_is_served_signed_in_only(outside, live, monkeypatch, tmp_path):
    import routes.outside as ro
    from fastapi.testclient import TestClient
    page = tmp_path / "static" / "outside-live.html"
    monkeypatch.setattr(ro, "DASHBOARD_DIR", str(tmp_path))
    assert outside.owner.get(f"/outside/live/{live.hid}").status_code == 404      # no page file yet
    page.parent.mkdir()
    page.write_text("<!doctype html><title>Live</title>")
    r = outside.owner.get(f"/outside/live/{live.hid}")
    assert r.status_code == 200 and "<title>Live</title>" in r.text
    anon = TestClient(outside.app, follow_redirects=False)
    r = anon.get(f"/outside/live/{live.hid}")
    assert r.status_code in (302, 307) and r.headers["location"] == "/auth"
    assert outside.owner.get("/outside/live/not-an-id").status_code == 404
