"""The caller's live view, proxied inside CODEC (docs/GATE-HANDSHAKE-DESIGN.md section 5).

Only to the live origin set for the handoff's caller, only while the handoff is open. The phone's
one-time token is traded here for the live view's `gate_live` cookie, which stays in this process's
memory: the page never sees a Gate token. Frames are streamed through and never stored, logged or
audited. "At the Mac" is a GET of the mac link from here.
"""
from __future__ import annotations

import json
import threading
from typing import AsyncIterator, Dict, Optional, Tuple
from urllib.parse import urlsplit

import httpx

import codec_outside
import codec_words

ACTIONS = ("tap", "type", "key", "scroll", "done", "abandon")
MAX_BODY = 4096
_TIMEOUT = httpx.Timeout(10.0, connect=5.0)
_FRAMES_TIMEOUT = httpx.Timeout(10.0, connect=5.0, read=60.0)

_cookies: Dict[str, str] = {}
_lock = threading.Lock()


class LiveGone(Exception):
    """The handoff is closed, expired or unknown, or the live view answered 410."""


def _client(timeout=_TIMEOUT) -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=timeout, follow_redirects=False, trust_env=False)


def _origin(rec: dict) -> str:
    origin = codec_outside.live_origin(str(rec.get("caller") or ""))
    if not origin:
        raise LiveGone("no live view is set for this caller")
    return origin


def _host(origin: str) -> str:
    return urlsplit(origin).netloc


def _close(hid: str, how: str) -> None:
    with _lock:
        _cookies.pop(hid, None)
    codec_outside.set_handoff_state(hid, "closed", how)


def _open_record(hid: str) -> dict:
    rec = codec_outside.handoff(hid)
    if rec is None:
        with _lock:
            _cookies.pop(hid, None)
        raise LiveGone("this handoff is no longer open")
    return rec


def _gate_cookie(resp: httpx.Response) -> Optional[str]:
    for raw in resp.headers.get_list("set-cookie"):
        name, _, rest = raw.partition("=")
        if name.strip() == "gate_live":
            value = rest.split(";", 1)[0].strip()
            if len(value) == 32 and all(c in "0123456789abcdef" for c in value):
                return value
    return None


async def _session(hid: str) -> Tuple[dict, str, str]:
    """(record, origin, cookie): trade the phone link for the live view's cookie on first use."""
    rec = _open_record(hid)
    origin = _origin(rec)
    with _lock:
        cookie = _cookies.get(hid)
    if cookie:
        return rec, origin, cookie
    token = codec_outside.link_token(rec, "phone")
    if not token:
        _close(hid, "gone")
        raise LiveGone("the live view link was already used")
    async with _client() as c:
        resp = await c.get(f"{origin}/h/{hid}", params={"t": token}, headers={"host": _host(origin)})
    cookie = _gate_cookie(resp) if resp.status_code == 200 else None
    if not cookie:
        _close(hid, "gone")
        raise LiveGone("the live view did not open")
    with _lock:
        _cookies[hid] = cookie
    codec_outside.set_handoff_state(hid, "phone")      # one link used ends the other
    codec_outside._audit("outside_live_opened", {"handoff": hid[:8]})
    return rec, origin, cookie


async def frames(hid: str) -> AsyncIterator[bytes]:
    """The live view's server-sent frames, passed through as they come."""
    _rec, origin, cookie = await _session(hid)
    async with _client(_FRAMES_TIMEOUT) as c:
        async with c.stream("GET", f"{origin}/h/{hid}/frames",
                            headers={"host": _host(origin), "cookie": f"gate_live={cookie}",
                                     "accept": "text/event-stream"}) as resp:
            if resp.status_code == 410:
                _close(hid, "gone")
                raise LiveGone("the live view has ended")
            if resp.status_code != 200:
                raise LiveGone("the live view refused the frames")
            async for chunk in resp.aiter_raw():
                yield chunk


async def act(hid: str, action: str, body: dict) -> Tuple[int, bytes, str]:
    """POST one input to the live view; returns its (status, body, content type)."""
    if action not in ACTIONS:
        raise ValueError("unknown action")
    raw = json.dumps(body if isinstance(body, dict) else {}, ensure_ascii=False).encode()
    if len(raw) > MAX_BODY:
        raise ValueError("the body is too large")
    _rec, origin, cookie = await _session(hid)
    async with _client() as c:
        resp = await c.post(f"{origin}/h/{hid}/{action}", content=raw,
                            headers={"host": _host(origin), "cookie": f"gate_live={cookie}", "x-gate-live": "1",
                                     "origin": origin, "content-type": "application/json"})
    if resp.status_code == 410:
        _close(hid, "gone")
    elif action in ("done", "abandon") and resp.status_code < 300:
        _close(hid, action)
    return resp.status_code, resp.content, resp.headers.get("content-type", "")


async def at_mac(hid: str) -> None:
    """Open the caller's window at the Mac: a GET of the mac link. Using it ends the phone link too."""
    rec = _open_record(hid)
    if rec.get("state") != "open":
        raise LiveGone("the live view was already opened on the phone")
    origin = _origin(rec)
    token = codec_outside.link_token(rec, "mac")
    if not token:
        raise LiveGone(codec_words.here("this handoff has no live view link; the window is already open at the Mac"))
    async with _client() as c:
        resp = await c.get(f"{origin}/h/{hid}/mac", params={"t": token}, headers={"host": _host(origin)})
    _close(hid, "mac" if resp.status_code == 200 else "gone")
    if resp.status_code != 200:
        raise LiveGone("the live view has ended")


def forget(hid: str) -> None:
    with _lock:
        _cookies.pop(hid, None)
