"""Outside approvals and handoffs, passkeys and the proxied live view (docs/GATE-HANDSHAKE-DESIGN.md).

Two kinds of routes:
- Caller routes under /api/outside/v1 (a public prefix in the auth middleware): the Bastian broker's exact
  contract for a local program with its own key. Each route checks itself: this Mac only, no Origin header
  (a web page), and the caller key (x-gate-key or x-caller-key) in constant time.
- Owner routes: the HttpOnly session cookie, checked here. A request carrying the internal token or an
  Authorization header is refused (403): those are what local programs hold. Approve also needs a passkey.

Kill switch OUTSIDE_APPROVALS_ENABLED=false: caller routes answer 503 unavailable, owner routes 404 (not /api/passkeys).
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import time

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse

import codec_outside
import codec_outside_live
import codec_passkeys
import codec_words
from codec_outside import Refused
from routes import _shared
from routes._shared import AUTH_COOKIE_NAME, DASHBOARD_DIR, _NO_CACHE, _is_remote_request, _session_token_valid

router = APIRouter()

_ID = re.compile(r"[0-9a-f]{32}")
MAX_CALLER_BODY = 128 * 1024
_LOCKOUT_LADDER = (30, 60, 120, 300, 900, 1800)       # the PIN route's ladder (routes/auth.py)


def _refusal(code: str, error: str, status: int = 403) -> JSONResponse:
    return JSONResponse({"error": error, "code": code}, status_code=503 if code == "unavailable" else status)


# ── caller routes ───────────────────────────────────────────────────────────

def _caller_gate(request: Request, need_key: bool = True):
    """None and the caller's name, or a refusal."""
    if not codec_outside.enabled():
        return _refusal("unavailable", "outside approvals are switched off"), None
    if _is_remote_request(request):
        return _refusal("refused", codec_words.here("only programs on this Mac may call this")), None
    if request.headers.get("origin") is not None:
        return _refusal("refused", "a request from a web page is refused"), None
    if not need_key:
        return None, None
    key = request.headers.get("x-gate-key") or request.headers.get("x-caller-key") or ""
    caller = codec_outside.caller_for_key(key)
    if caller is None:
        return _refusal("refused", "unknown caller key"), None
    return None, caller


async def _caller_body(request: Request) -> dict:
    raw = await request.body()
    if len(raw) > MAX_CALLER_BODY:
        raise Refused("invalid", "the request is too large")
    if not raw.strip():
        return {}
    try:
        body = json.loads(raw)
    except ValueError:
        raise Refused("invalid", "the body is not JSON") from None
    if not isinstance(body, dict):
        raise Refused("invalid", "the body must be a JSON object")
    return body


def _refused_approval(caller, aid, step: str, exc: Refused) -> JSONResponse:
    codec_outside._audit("outside_approval_refused",
                         {"caller": caller, "approval": str(aid or "")[:8], "step": step, "code": exc.code},
                         level="warning", outcome="denied")
    return _refusal(exc.code, str(exc))


@router.get("/api/outside/v1/health")
async def caller_health(request: Request):
    refusal, _ = _caller_gate(request, need_key=False)
    if refusal is not None:
        return refusal
    return {"ok": True, "sealed": False}


@router.post("/api/outside/v1/approvals")
async def caller_request_approval(request: Request):
    refusal, caller = _caller_gate(request)
    if refusal is not None:
        return refusal
    try:
        out = codec_outside.request_approval(caller, await _caller_body(request))
    except Refused as exc:
        return _refused_approval(caller, "", "request", exc)
    return JSONResponse(out, status_code=201)


@router.get("/api/outside/v1/approvals/{aid}")
async def caller_approval_status(aid: str, request: Request):
    refusal, caller = _caller_gate(request)
    if refusal is not None:
        return refusal
    try:
        return codec_outside.approval_status(caller, aid)
    except Refused as exc:
        return _refusal(exc.code, str(exc))


@router.post("/api/outside/v1/approvals/{aid}/use")
async def caller_use_approval(aid: str, request: Request):
    refusal, caller = _caller_gate(request)
    if refusal is not None:
        return refusal
    try:
        return codec_outside.use_approval(caller, aid, await _caller_body(request))
    except Refused as exc:
        return _refused_approval(caller, aid, "use", exc)


@router.post("/api/outside/v1/approvals/{aid}/burn")
async def caller_burn_approval(aid: str, request: Request):
    refusal, caller = _caller_gate(request)
    if refusal is not None:
        return refusal
    try:
        await _caller_body(request)
        return codec_outside.burn_approval(caller, aid)
    except Refused as exc:
        return _refusal(exc.code, str(exc))


@router.post("/api/outside/v1/notify")
async def caller_notify(request: Request):
    refusal, caller = _caller_gate(request)
    if refusal is not None:
        return refusal
    try:
        return codec_outside.open_handoff(caller, await _caller_body(request))
    except Refused as exc:
        return _refusal(exc.code, str(exc))


@router.post("/api/outside/v1/mail")
async def caller_mail(request: Request):
    refusal, caller = _caller_gate(request)
    if refusal is not None:
        return refusal
    try:
        body = await _caller_body(request)
        return await asyncio.to_thread(codec_outside.send_mail, caller, body)
    except Refused as exc:      # a bad body is 400 here, as Gate's fake broker answers it; the code is what Gate reads
        return _refusal(exc.code, str(exc), 400 if exc.code == "invalid" else 403)


# ── owner routes ────────────────────────────────────────────────────────────

def _owner_refusal(request: Request, passkeys: bool = False):
    """None when the request is the owner's own signed-in page; else the answer to send. The passkey routes do not
    follow the outside switch: a passkey also logs in, so it must stay possible to remove one."""
    if not passkeys and not codec_outside.enabled():
        return JSONResponse({"error": "not found"}, status_code=404)
    if request.headers.get("x-internal-token") is not None or request.headers.get("authorization") is not None:
        return _refusal("refused", "only the owner's signed-in page may do this")
    if not _session_token_valid(request.cookies.get(AUTH_COOKIE_NAME)):
        return _refusal("refused", "Sign in to CODEC first", status=401)
    return None


def _rp(request: Request):
    from routes.auth import _is_https
    return codec_passkeys.rp_for("https" if _is_https(request) else "http", request.headers.get("host", ""))


def _passkey_refusal(exc: codec_passkeys.PasskeyError) -> JSONResponse:
    status = 400 if exc.code in ("invalid", "ip_host") else 403
    return JSONResponse({"error": str(exc), "code": exc.code}, status_code=status)


async def _owner_body(request: Request, limit: int = 32 * 1024) -> dict:
    raw = await request.body()
    if len(raw) > limit:
        raise ValueError("the request is too large")
    if not raw.strip():
        return {}
    body = json.loads(raw)
    if not isinstance(body, dict):
        raise ValueError("the body must be a JSON object")
    return body


def _challenge_material(rec: dict) -> bytes:
    return f"{rec['id']}|{rec['digest']}|{rec['expires']}".encode()


@router.post("/api/outside/approvals/{aid}/challenge")
async def owner_approval_challenge(aid: str, request: Request):
    refusal = _owner_refusal(request)
    if refusal is not None:
        return refusal
    try:
        rec = codec_outside.pending_approval(aid)
        origin, rp_id = _rp(request)
        return codec_passkeys.assertion_options("approve", f"{aid}:{rec['digest']}", rp_id, origin,
                                                material=_challenge_material(rec))
    except Refused as exc:
        return _refusal(exc.code, str(exc))
    except codec_passkeys.PasskeyError as exc:
        return _passkey_refusal(exc)


@router.post("/api/outside/approvals/{aid}/approve")
async def owner_approve(aid: str, request: Request):
    refusal = _owner_refusal(request)
    if refusal is not None:
        return refusal
    try:
        body = await _owner_body(request)
    except ValueError as exc:
        return _refusal("invalid", str(exc), status=400)
    try:
        rec = codec_outside.pending_approval(aid)
        origin, rp_id = _rp(request)
        credential = codec_passkeys.verify("approve", f"{aid}:{rec['digest']}", rp_id, origin, body)
        codec_outside.decide(aid, True, rec["digest"], credential)
    except Refused as exc:
        return _refused_approval(None, aid, "approve", exc)
    except codec_passkeys.PasskeyError as exc:
        codec_outside._audit("outside_approval_refused", {"approval": aid[:8], "step": "passkey", "code": exc.code},
                             level="warning", outcome="denied")
        return _passkey_refusal(exc)
    return {"status": "approved"}


@router.post("/api/outside/approvals/{aid}/decline")
async def owner_decline(aid: str, request: Request):
    refusal = _owner_refusal(request)
    if refusal is not None:
        return refusal
    try:
        codec_outside.decide(aid, False)
    except Refused as exc:
        return _refusal(exc.code, str(exc))
    return {"status": "declined"}


@router.post("/api/outside/handoffs/{hid}/mac")
async def owner_handoff_mac(hid: str, request: Request):
    refusal = _owner_refusal(request)
    if refusal is not None:
        return refusal
    try:
        await codec_outside_live.at_mac(hid)
    except codec_outside_live.LiveGone as exc:
        return _refusal("expired", str(exc), status=410)
    except httpx.HTTPError:
        return _refusal("unavailable", "the live view did not answer")
    return {"ok": True}


@router.get("/outside/live/{hid}", response_class=HTMLResponse)
async def owner_live_page(hid: str, request: Request):
    if not codec_outside.enabled() or not _ID.fullmatch(hid):
        return HTMLResponse("Not found", status_code=404)
    refusal = _owner_refusal(request)
    if refusal is not None:
        return RedirectResponse(url="/auth") if refusal.status_code == 401 else refusal
    path = os.path.join(DASHBOARD_DIR, "static", "outside-live.html")
    if not os.path.isfile(path):
        return HTMLResponse("Not found", status_code=404)
    with open(path, encoding="utf-8") as f:
        return HTMLResponse(codec_words.page(f.read()), headers=_NO_CACHE)


@router.get("/api/outside/live/{hid}/frames")
async def owner_live_frames(hid: str, request: Request):
    refusal = _owner_refusal(request)
    if refusal is not None:
        return refusal
    try:
        await codec_outside_live._session(hid)
    except codec_outside_live.LiveGone as exc:
        return _refusal("expired", str(exc), status=410)
    except httpx.HTTPError:
        return _refusal("unavailable", "the live view did not answer")

    async def _stream():
        try:
            async for chunk in codec_outside_live.frames(hid):
                yield chunk
        except (codec_outside_live.LiveGone, httpx.HTTPError):
            return          # the page's EventSource asks again and gets 410

    return StreamingResponse(_stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


@router.post("/api/outside/live/{hid}/{action}")
async def owner_live_action(hid: str, action: str, request: Request):
    refusal = _owner_refusal(request)
    if refusal is not None:
        return refusal
    if action not in codec_outside_live.ACTIONS:
        return JSONResponse({"error": "not found"}, status_code=404)
    try:
        body = await _owner_body(request, limit=codec_outside_live.MAX_BODY)
        status, content, ctype = await codec_outside_live.act(hid, action, body)
    except ValueError as exc:
        return _refusal("invalid", str(exc), status=400)
    except codec_outside_live.LiveGone as exc:
        return _refusal("expired", str(exc), status=410)
    except httpx.HTTPError:
        return _refusal("unavailable", "the live view did not answer")
    return Response(content=content, status_code=status, media_type=ctype or None)


# ── passkeys ────────────────────────────────────────────────────────────────

@router.get("/api/passkeys")
async def passkeys_list(request: Request):
    refusal = _owner_refusal(request, passkeys=True)
    if refusal is not None:
        return refusal
    try:
        rp_id = _rp(request)[1]
    except codec_passkeys.PasskeyError:
        rp_id = None
    return {"passkeys": codec_passkeys.list_passkeys(), "rp_id": rp_id}


async def _check_pin(request: Request, pin: str):
    """The owner's PIN typed again, with the PIN route's lockouts. None when right, else the answer."""
    import routes.auth as auth
    from codec_pinhash import verify_pin
    if not auth.AUTH_PIN_HASH:
        return _refusal("no_pin", "Set a PIN in Settings > Security first: adding a passkey asks for it.", status=400)
    client = auth._client_key(request)
    attempt = _shared._pin_attempts.get(client, {"count": 0, "locked_until": 0.0, "lockout_level": 0})
    if auth._global_fail_locked() or time.time() < attempt.get("locked_until", 0.0):
        return _refusal("rate", "Too many wrong PINs. Try again later.", status=429)
    if await asyncio.to_thread(verify_pin, str(pin or ""), auth.AUTH_PIN_HASH):
        _shared._pin_attempts.pop(client, None)
        return None
    auth._record_global_fail()
    attempt = _shared._pin_attempts.get(client, {"count": 0, "locked_until": 0.0, "lockout_level": 0})
    attempt["count"] = attempt.get("count", 0) + 1
    if attempt["count"] >= 5:
        level = min(attempt.get("lockout_level", 0), len(_LOCKOUT_LADDER) - 1)
        attempt.update(locked_until=time.time() + _LOCKOUT_LADDER[level], lockout_level=level + 1, count=0)
    _shared._pin_attempts[client] = attempt
    _shared._audit_event("auth_failed", outcome="error", level="warning", method="pin", error="wrong_pin",
                         purpose="passkey")
    return _refusal("pin", "Wrong PIN.")


@router.post("/api/passkeys/register/begin")
async def passkeys_register_begin(request: Request):
    refusal = _owner_refusal(request, passkeys=True)
    if refusal is not None:
        return refusal
    try:
        body = await _owner_body(request)
    except ValueError as exc:
        return _refusal("invalid", str(exc), status=400)
    pin_refusal = await _check_pin(request, body.get("pin"))
    if pin_refusal is not None:
        return pin_refusal
    try:
        origin, rp_id = _rp(request)
        return await asyncio.to_thread(codec_passkeys.register_options, rp_id, origin, str(body.get("name") or ""))
    except codec_passkeys.PasskeyError as exc:
        return _passkey_refusal(exc)


@router.post("/api/passkeys/register/finish")
async def passkeys_register_finish(request: Request):
    refusal = _owner_refusal(request, passkeys=True)
    if refusal is not None:
        return refusal
    try:
        body = await _owner_body(request)
        origin, rp_id = _rp(request)
        cred = codec_passkeys.register(rp_id, origin, body)
    except ValueError as exc:
        return _refusal("invalid", str(exc), status=400)
    except codec_passkeys.PasskeyError as exc:
        return _passkey_refusal(exc)
    return {"ok": True, "id": cred}


@router.delete("/api/passkeys/{cred_id}")
async def passkeys_remove(cred_id: str, request: Request):
    refusal = _owner_refusal(request, passkeys=True)
    if refusal is not None:
        return refusal
    if not codec_passkeys.remove(cred_id):
        return JSONResponse({"error": "no such passkey", "code": "unknown"}, status_code=404)
    return {"ok": True}


# ── callers ─────────────────────────────────────────────────────────────────

@router.get("/api/outside/callers")
async def callers_list(request: Request):
    refusal = _owner_refusal(request)
    if refusal is not None:
        return refusal
    return {"callers": codec_outside.list_callers(), "known": codec_outside.known_callers()}


@router.post("/api/outside/callers")
async def callers_add(request: Request):
    refusal = _owner_refusal(request)
    if refusal is not None:
        return refusal
    try:
        body = await _owner_body(request)
        return {"ok": True, "key_file": codec_outside.add_caller(str(body.get("name") or ""))}
    except ValueError as exc:
        return _refusal("invalid", str(exc), status=400)
    except Refused as exc:
        return _refusal(exc.code, str(exc), status=400)


@router.delete("/api/outside/callers/{name}")
async def callers_remove(name: str, request: Request):
    refusal = _owner_refusal(request)
    if refusal is not None:
        return refusal
    if not codec_outside.remove_caller(name):
        return JSONResponse({"error": "no such caller", "code": "unknown"}, status_code=404)
    return {"ok": True}
