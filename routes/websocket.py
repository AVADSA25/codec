"""CODEC Dashboard -- WebSocket routes (voice pipeline)."""
import hmac
import logging
import os
from urllib.parse import urlparse

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse

import codec_portable
import codec_words
from routes._shared import DASHBOARD_DIR, _NO_CACHE
from routes.tts import SPEECH_NOT_ON_WINDOWS

router = APIRouter()
log = logging.getLogger("codec.ws")


def _ws_origin_ok(websocket) -> bool:
    """The cross-site rule AuthMiddleware applies to POST/PUT/DELETE/PATCH, for the WebSocket handshake.

    A browser always sends Origin on a WebSocket handshake and a page cannot change it. The login cookie
    does not stand in for this check: SameSite=Lax only keeps out other *sites*, so a page on another
    port of 127.0.0.1 (a Vibe app in run mode), or on a sibling host of the tunnel domain, still sends
    the cookie. No Origin header means not a browser (curl, tests, bridges); `_ws_authorized` still applies.
    """
    origin = websocket.headers.get("origin", "")
    if not origin:
        return True
    if origin == "null":  # a sandboxed frame, such as the Vibe preview
        return False
    o_host = urlparse(origin).netloc.lower()
    if o_host == (websocket.headers.get("host", "") or "").lower():
        return True
    from codec_dashboard import AuthMiddleware  # lazy: codec_dashboard imports this module
    return o_host in AuthMiddleware.TRUSTED_ORIGIN_HOSTS


def _ws_authorized(websocket) -> bool:
    """N1 (re-audit): mirror the HTTP AuthMiddleware gate for the WS handshake.

    BaseHTTPMiddleware (AuthMiddleware's base) only runs on the `http` scope,
    NOT `websocket` — so /ws/voice was unauthenticated. This replicates the
    HTTP Layers 0/1/2: when nothing is configured, only this Mac; else accept a matching dashboard_token (via `?token=` or an Authorization:
    Bearer header) OR a valid biometric session cookie (TOTP-verified per
    _verify_biometric_session). Never raises — returns False on any error.
    """
    # Imported lazily so test monkeypatches of these module attrs take effect.
    from routes._shared import (
        AUTH_ENABLED,
        _auth_available,
        _is_remote_request,
        _verify_biometric_session,
    )
    try:
        from codec_config import get_dashboard_token
        token = get_dashboard_token() or ""
    except Exception:
        token = ""
    biometric = bool(AUTH_ENABLED) and bool(_auth_available())

    # Layer 0 — nothing configured → this Mac only, the same rule as HTTP
    # (AuthMiddleware). Tunnel and LAN clients need a PIN or token.
    if not token and not biometric:
        return not _is_remote_request(websocket)

    # Layer 1 — dashboard_token bearer, presented as ?token= or Authorization.
    if token:
        presented = websocket.query_params.get("token", "") or ""
        if not presented:
            hdr = websocket.headers.get("authorization", "") or ""
            if hdr.lower().startswith("bearer "):
                presented = hdr[7:]
        if presented and hmac.compare_digest(presented, token):
            return True

    # Layer 2 — biometric/PIN session cookie (TOTP-enforced inside the helper).
    if biometric:
        try:
            if _verify_biometric_session(websocket):
                return True
        except Exception:
            return False

    return False


@router.get("/voice", response_class=HTMLResponse)
async def voice_page():
    """Serve the voice call UI."""
    voice_path = os.path.join(DASHBOARD_DIR, "codec_voice.html")
    with open(voice_path) as f:
        return HTMLResponse(codec_words.page(f.read()), headers=_NO_CACHE)


@router.websocket("/ws/voice")
async def voice_websocket(websocket: WebSocket):
    """WebSocket endpoint -- one VoicePipeline per connection.
    Pass ?resume=<session_id> to resume a dropped session."""
    # N1 (re-audit): authenticate the handshake — AuthMiddleware can't (it's
    # HTTP-scope only). Reject before accept() so the voice→skill pipeline is
    # never reachable unauthenticated when the dashboard is exposed.
    if not _ws_origin_ok(websocket):
        log.warning("CROSS-SITE WS REJECTED: origin=%s", websocket.headers.get("origin", "")[:80])
        await websocket.close(code=4403)  # 4403 = application "Forbidden"
        return
    if not _ws_authorized(websocket):
        await websocket.close(code=4401)  # 4401 = application "Unauthorized"
        return
    await websocket.accept()
    if codec_portable.WINDOWS:
        await websocket.send_json({"type": "transcript", "role": "system", "text": SPEECH_NOT_ON_WINDOWS})
        await websocket.close(code=1000, reason=SPEECH_NOT_ON_WINDOWS)
        return
    from codec_metrics import metrics
    metrics.inc("codec_voice_sessions_total")
    resume_id = websocket.query_params.get("resume")
    # ?pcm=1: the page can play streamed voice 02 chunks (docs/CODEC-VOICE-02-LIVE-DESIGN.md). A page opened before that
    # shipped, or any other client, does not send it and keeps getting whole audio files.
    client_pcm = websocket.query_params.get("pcm") == "1"
    # ?chat=<id>: the call was started from that chat (docs/VOICE-IN-CHAT-AND-VIBE-PANES-DESIGN.md). The pipeline
    # checks the id, reads the chat's newest lines itself and adds the call to it at the end; the page sends no text.
    chat_id = websocket.query_params.get("chat") or None
    print(f"[Voice] WebSocket connected{' (resume=' + resume_id + ')' if resume_id else ''}")
    from codec_voice import VoicePipeline
    pipeline = VoicePipeline(websocket, resume_session_id=resume_id, client_pcm=client_pcm, chat_id=chat_id)
    try:
        await pipeline.run()
    except WebSocketDisconnect:
        print("[Voice] WebSocket disconnected cleanly")
    except Exception as e:
        print(f"[Voice] WebSocket error: {e}")
    finally:
        pipeline.save_to_memory()
        await pipeline.close()
