"""CODEC Vision — the single canonical screen-vision helper (A-11, PR-3E).

Before this, the Gemini-Flash → local-Qwen-VL fallback was hand-rolled in three
places with drifting shapes: `codec.py` (sync), `codec_voice._analyze_screenshot`
(async), and `codec_session.screenshot_ctx` (sync, local-only). A model upgrade
or vision-API fix meant editing all three.

Canonical API:
    describe_sync(image_b64, prompt, *, mime, max_tokens)        -> str
    await describe_async(image_b64, prompt, *, mime, max_tokens, http) -> str

Both: try Gemini Flash first (only when `vision_provider` is set to "gemini"
and a key is present; unset means local, D-37), fall back to the local Qwen-VL
`/chat/completions` endpoint. Return
the description text, or "" on failure. Config is read live from codec_config
(so provider/model/key changes + Keychain migration take effect without restart).
"""
from __future__ import annotations

import logging
from typing import Any, Optional, Tuple

import codec_models
import codec_portable

log = logging.getLogger("codec.vision")

_GEMINI_MODEL = "gemini-2.0-flash"

# Models CODEC ships or offers that read text only (codec_models.TEXT_ONLY_MODELS).
# A screenshot sent to one is not seen, so the reply would be a guess: vision
# answers "" (the callers' failure path) instead.
_TEXT_ONLY_MODELS = codec_models.TEXT_ONLY_MODELS


def _sees_images(model: str) -> bool:
    if model in _TEXT_ONLY_MODELS:
        log.warning("Local vision skipped: %s reads text only and no vision_model is set", model)
        return False
    return True


def _vision_config() -> Tuple[str, str, str, str]:
    """(provider, gemini_key, local_url, local_model) read live from config.
    Falls back to safe defaults if codec_config can't be imported."""
    try:
        from codec_config import cfg, QWEN_VISION_URL, QWEN_VISION_MODEL, get_gemini_api_key
        gem = get_gemini_api_key() or ""
        # D-37: local unless the owner sets vision_provider; a Gemini key alone
        # no longer sends the screen or an image to Google.
        provider = cfg.get("vision_provider", "local")
        # P-013: with no vision_model, name the model the chat server holds when
        # vision goes to that server (asking it for another one unloads it).
        import codec_models
        if codec_portable.WINDOWS:
            return (provider, gem, *_own_address())
        model = codec_models.vision_model(cfg, QWEN_VISION_URL, QWEN_VISION_MODEL)
        return provider, gem, QWEN_VISION_URL, model
    except Exception as e:  # pragma: no cover — defensive
        log.warning("vision config unavailable: %s", e)
        if codec_portable.WINDOWS:
            return "local", "", "", ""
        return "local", "", "http://localhost:8083/v1", "qwen-vl"


def _own_address() -> Tuple[str, str]:
    """(address, model) a picture goes to on Windows: the owner's
    vision_base_url, else the chat address. ("", "") with neither; a chat model on this computer
    (Ollama) needs vision_model, because most of them read text only and would guess."""
    import codec_cloud_models
    from codec_config import load_config
    cfg = load_config()     # live: the connect screen may have written it after this process started
    url, chat = (str(cfg.get(k) or "") for k in ("vision_base_url", "llm_base_url"))
    if url and not codec_models.same_server(url, codec_models.DEFAULT_BASE_URL):
        return url, codec_models.vision_model(cfg, url, codec_models.default_for("vision"))
    pinned = str(cfg.get("vision_model") or "")
    if (chat and not codec_models.same_server(chat, codec_models.DEFAULT_BASE_URL)
            and (pinned or not codec_cloud_models.is_local_url(chat))):
        return chat, pinned or str(cfg.get("llm_model") or "")
    if codec_models.same_server(chat, codec_models.DEFAULT_BASE_URL):    # the model of this PC sees pictures itself
        return chat, str(cfg.get("llm_model") or "")
    log.warning("Picture not read: set vision_model (and vision_base_url) to a model that reads pictures")
    return "", ""


def _gemini_payload(image_b64: str, prompt: str, mime: str, max_tokens: int) -> dict:
    return {
        "contents": [{"parts": [
            {"inlineData": {"mimeType": mime, "data": image_b64}},
            {"text": prompt},
        ]}],
        "generationConfig": {"maxOutputTokens": max_tokens},
    }


_GEMINI_URL = f"https://generativelanguage.googleapis.com/v1beta/models/{_GEMINI_MODEL}:generateContent"


def _parse_gemini(rj: dict) -> str:
    try:
        parts = rj.get("candidates", [])[0].get("content", {}).get("parts", [])
        return (parts[0].get("text", "") if parts else "").strip()
    except (IndexError, AttributeError, TypeError):
        return ""


def _local_payload(image_b64: str, prompt: str, mime: str, model: str, max_tokens: int) -> dict:
    return {
        "model": model,
        "messages": [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{image_b64}"}},
            {"type": "text", "text": prompt},
        ]}],
        "max_tokens": max_tokens,
    }


def _parse_local(rj: dict) -> str:
    try:
        return (rj["choices"][0]["message"].get("content") or "").strip()
    except (KeyError, IndexError, TypeError):
        return ""


def describe_sync(image_b64: str, prompt: str, *, mime: str = "image/png",
                  max_tokens: int = 800, timeout: float = 120.0) -> str:
    """Synchronous (requests) vision describe. Gemini Flash → local Qwen-VL."""
    import requests
    provider, gem_key, local_url, local_model = _vision_config()

    if provider == "gemini" and gem_key:
        try:
            r = requests.post(_GEMINI_URL, headers={"x-goog-api-key": gem_key},   # in the address it would reach the log
                              json=_gemini_payload(image_b64, prompt, mime, max_tokens),
                              timeout=min(timeout, 30.0))
            if r.status_code == 200:
                txt = _parse_gemini(r.json())
                if txt:
                    return txt
            log.info("Gemini vision %s; falling back to local", r.status_code)
        except Exception as e:
            log.info("Gemini vision error (%s); falling back to local", e)

    if not _sees_images(local_model):
        return ""
    if codec_portable.WINDOWS:
        if not local_url:
            return ""
        import codec_llm
        try:
            return codec_llm.call(_local_payload(image_b64, prompt, mime, local_model, max_tokens)["messages"],
                                  base_url=local_url, model=local_model, max_tokens=max_tokens,
                                  timeout=timeout, raise_on_error=True)
        except codec_llm.LLMError:
            log.warning("Picture not read: the model address gave no answer to it")
            return ""
    try:
        r = requests.post(local_url.rstrip("/") + "/chat/completions",
                          json=_local_payload(image_b64, prompt, mime, local_model, max_tokens),
                          headers={"Content-Type": "application/json"}, timeout=timeout)
        if r.status_code == 200:
            return _parse_local(r.json())
        log.warning("Local vision returned %s: %s", r.status_code, r.text[:200])
    except Exception as e:
        log.warning("Local vision error: %s", e)
    return ""


async def describe_async(image_b64: str, prompt: str, *, mime: str = "image/jpeg",
                         max_tokens: int = 500, timeout: float = 120.0,
                         http: Optional[Any] = None) -> str:
    """Async (httpx) vision describe. Gemini Flash → local Qwen-VL. Reuses the
    caller's httpx client if given (e.g. VoicePipeline._http), else makes one."""
    import httpx
    provider, gem_key, local_url, local_model = _vision_config()
    own_client = http is None
    client = http or httpx.AsyncClient(timeout=timeout)
    try:
        if provider == "gemini" and gem_key:
            try:
                r = await client.post(_GEMINI_URL, headers={"x-goog-api-key": gem_key},
                                      json=_gemini_payload(image_b64, prompt, mime, max_tokens),
                                      timeout=min(timeout, 30.0))
                if r.status_code == 200:
                    txt = _parse_gemini(r.json())
                    if txt:
                        return txt
                log.info("Gemini vision %s; falling back to local", r.status_code)
            except Exception as e:
                log.info("Gemini vision error (%s); falling back to local", e)

        if not _sees_images(local_model):
            return ""
        if codec_portable.WINDOWS:
            if not local_url:
                return ""
            import codec_llm
            try:
                return await codec_llm.acall(
                    _local_payload(image_b64, prompt, mime, local_model, max_tokens)["messages"],
                    base_url=local_url, model=local_model, max_tokens=max_tokens,
                    http=client, raise_on_error=True)
            except codec_llm.LLMError:
                log.warning("Picture not read: the model address gave no answer to it")
                return ""
        try:
            r = await client.post(local_url.rstrip("/") + "/chat/completions",
                                  json=_local_payload(image_b64, prompt, mime, local_model, max_tokens),
                                  headers={"Content-Type": "application/json"}, timeout=timeout)
            if r.status_code == 200:
                return _parse_local(r.json())
            log.warning("Local vision returned %s: %s", r.status_code, r.text[:200])
        except Exception as e:
            log.warning("Local vision error: %s", e)
        return ""
    finally:
        if own_client:
            await client.aclose()
