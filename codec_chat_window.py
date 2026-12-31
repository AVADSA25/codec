"""How much of a chat goes to the model each turn (docs/CHAT-CONTEXT-WINDOW-DESIGN.md).

The window belongs to the model in use. `window()` reads, in this order: the owner's
choice in config.json:chat_context ({"<model id>": tokens or "auto"}), the older
chat_prompt_token_budget (one number for every model), Auto. Numbers are estimated
tokens (routes.chat.estimate_prompt_tokens), so what a model states as its limit is
lowered by the room for thinking and by 15 % before it is used.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

import codec_cloud_models
import codec_models
import codec_portable
import codec_thinking

DEFAULT_WINDOW = 12000          # a model nobody states a limit for (an engine that reads the whole chat again)
MIN_WINDOW = 2000
MAX_WINDOW = 1_048_576          # the largest number a setting takes
CLOUD_AUTO = 32000              # a cloud model bills every token of every message
STEPS = (12_000, 32_000, 64_000, 80_000, 128_000, 256_000, 512_000)
UNKNOWN_CLOUD_TOP = 128_000     # choices for a model with no stated limit stop here
UNKNOWN_LOCAL_TOP = 32_000
READ_TOKENS_PER_S = 1200        # first read of a chat on the Studio, measured 31 Dec 2026


def _number(raw: Any) -> Optional[int]:
    """A window as stored: 0 = no cap, at least MIN_WINDOW, None when it is not a number."""
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    return 0 if value <= 0 else max(value, MIN_WINDOW)


def most(limit: Optional[int]) -> Optional[int]:
    """The largest window for a model that takes `limit` tokens: room for thinking off first
    (at most a quarter of the limit), then 15 % because the count is an estimate."""
    if not limit:
        return None
    return max(MIN_WINDOW, int((limit - min(codec_thinking.CEILING, limit // 4)) * 0.85))


def _windows_own_model(cfg: Dict[str, Any]) -> bool:
    return codec_portable.WINDOWS and codec_models.same_server(
        cfg.get("llm_base_url"), codec_models.DEFAULT_BASE_URL)


def _auto(cfg: Dict[str, Any], cloud: bool, top: Optional[int]) -> int:
    if _windows_own_model(cfg):
        import codec_win_llm
        return codec_win_llm.PROMPT_TOKENS       # a PC's processor reads them, not a graphics card
    if cloud:
        return min(CLOUD_AUTO, top or CLOUD_AUTO)
    if top is None:
        return DEFAULT_WINDOW
    step = 10_000 if top >= 20_000 else 1000
    return max(MIN_WINDOW, top // step * step)


def _set(cfg: Dict[str, Any], model: str) -> Any:
    """The number set for this model, "auto", or None when nothing is set."""
    per_model = cfg.get("chat_context")
    chosen = per_model.get(model) if isinstance(per_model, dict) else None
    if chosen == "auto":
        return "auto"
    value = _number(chosen)
    if value is None and "chat_prompt_token_budget" in cfg:
        value = _number(cfg["chat_prompt_token_budget"])
        return DEFAULT_WINDOW if value is None else value
    return value


def window(config: Optional[Dict[str, Any]], model: str) -> int:
    """Estimated tokens of chat that go to `model` in one turn; 0 = no cap. A stored number
    above what the model can take is lowered here, so a switch to a smaller model never
    breaks a chat. May ask the local engine for its limit: call it off the event loop."""
    cfg = config or {}
    top = most(codec_models.context_limit(model, cfg))
    value = _set(cfg, model)
    if value is None or value == "auto":
        return _auto(cfg, codec_cloud_models.entry_for_id(model, cfg) is not None, top)
    return min(value, top) if value and top else value


def describe(config: Optional[Dict[str, Any]], model: str) -> Dict[str, Any]:
    """What the pages show for the model in use: the window, whether it is the owner's choice,
    Auto's number, and the choices this model can take with what each one costs."""
    cfg = config or {}
    entry = codec_cloud_models.entry_for_id(model, cfg)
    limit = codec_models.context_limit(model, cfg)
    top = most(limit)
    highest = top or (UNKNOWN_CLOUD_TOP if entry is not None else UNKNOWN_LOCAL_TOP)
    sizes: List[int] = [n for n in STEPS if n <= highest]
    if top and (not sizes or top >= sizes[-1] * 1.25):
        sizes.append(top // 1000 * 1000)         # all this model can take
    price = codec_cloud_models.prices(entry) if entry is not None else None
    choices = []
    for n in sizes:
        row: Dict[str, Any] = {"tokens": n}
        if entry is None:
            row["first_read_s"] = round(n / READ_TOKENS_PER_S)
        elif price:
            row["usd"] = round(n * price[0] / 1e6, 4)
        choices.append(row)
    chosen = _set(cfg, model)
    return {"model": model, "cloud": entry is not None, "limit": limit, "window": window(cfg, model),
            "choice": None if chosen == "auto" else chosen, "auto": _auto(cfg, entry is not None, top), "choices": choices}
