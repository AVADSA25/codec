"""How much a native-thinking local model may think, per use (docs/QWEN4-LIMITS-DESIGN.md).

Qwen4 thinks before it answers when asked to, and its thinking has no end of its own
(one question thought for 15 minutes and 32,000 tokens and never answered). This module
decides, per use (chat, Think, voice, ...), whether a request thinks, how much
(`thinking_budget`, which the mlx-vlm server enforces by forcing the end of the
thinking block), how many tokens are left for the answer, and which sampling it sends.
It also holds the runaway-thinking loop check that `codec_llm` runs on the reasoning
stream, and the shared repeat check the chat uses on the answer.

`plan()` returns None, and the caller sends exactly what it sent before, for any model
that is not a native-thinking model, a cloud entry, a model that declares `no_think`,
and when the kill switch is on (`config.json:thinking.enabled=false` or env
`THINKING_PLAN_ENABLED=false`). Settings are read per call (no restart).

Standard library only, plus `codec_models` (looked up lazily) and `codec_audit` for the
two audit lines.
"""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field, replace
from typing import Any, Dict, List, Optional

log = logging.getLogger("codec.thinking")

# ── Starting values ──────────────────────────────────────────────────────────
# Every number in this block is the design's starting value, marked "set from
# benchmark" there: replace them with the figures in the benchmark report
# (REPORT.md). The owner can override most of them in config.json:thinking.
CEILING = 32000             # the largest thinking budget any use may get
BUDGET_MIN = 256            # a budget above 0 and below this is raised to it
ANSWER_MIN, ANSWER_MAX = 64, 32000
USES: Dict[str, Dict[str, Any]] = {
    # answer_tokens None: the caller's own max_tokens.
    "chat":        {"budget": 4000,  "answer_tokens": 28000, "sampling": "thinking"},
    "think":       {"budget": 16000, "answer_tokens": 28000, "sampling": "thinking"},
    # The page with Think off sends thinking=false: answer at once (owner, 11 Dec 2026).
    "chat_fast":   {"budget": 0,     "answer_tokens": 28000, "sampling": "answer"},
    "vibe_chat":   {"budget": 4000,  "answer_tokens": 28000, "sampling": "thinking"},
    "voice":       {"budget": 300,   "answer_tokens": 2000,  "sampling": "thinking"},
    "voice_flash": {"budget": 0,     "answer_tokens": 2000,  "sampling": "answer"},
    "crew":        {"budget": 8000,  "answer_tokens": 4000,  "sampling": "thinking"},
    "project":     {"budget": 16000, "answer_tokens": 4000,  "sampling": "thinking"},
    "overnight":   {"budget": 32000, "answer_tokens": 4000,  "sampling": "thinking"},
    "vibe_agent":  {"budget": 0,     "answer_tokens": 3000,  "sampling": "answer"},
    "exact":       {"budget": 0,     "answer_tokens": None,  "sampling": "exact"},
}
SAMPLING: Dict[str, Dict[str, float]] = {   # the model card's values
    "thinking": {"temperature": 1.0, "top_p": 0.95, "top_k": 20, "presence_penalty": 0},
    "answer":   {"temperature": 0.7, "top_p": 0.8,  "top_k": 20, "presence_penalty": 1.5},
}
SAMPLING_BOUNDS = {"temperature": (0.0, 2.0), "top_p": (0.05, 1.0),
                   "top_k": (0, 200), "presence_penalty": (-2.0, 2.0)}
DECODE_TPS_FLOOR = 30.0     # slowest decode speed assumed for a deadline (tokens/s)
DECODE_TPS_BOUNDS = (5.0, 200.0)
PROMPT_TPS = 500.0          # prompt reading speed assumed for a deadline (tokens/s)
CHARS_PER_TOKEN = 4.0
LOOP_CHECK_EVERY = 200      # reasoning deltas (about one token each) between checks
REPEAT_WINDOW = 2400        # characters the repeat check looks at (the answer cut's window)
STALL_MIN_TOKENS = 3000     # the no-progress check starts after this much reasoning
STALL_WORDS = 2000          # ... and looks at the last this many words
STALL_NGRAM = 6             # ... as sequences of this many words
STALL_RATIO = 0.35          # distinct share under which it is going in circles
STALL_RATIO_BOUNDS = (0.1, 0.9)
NOTES_MAX_CHARS = 6000      # reasoning handed to the second call
# ─────────────────────────────────────────────────────────────────────────────

LOOP_LINE = "Thinking went in circles; answering from what it had."
_NOTES_HEAD = "[NOTES SO FAR — your own reasoning, cut because it was going in circles]"
_NOTES_HEAD_NO_ANSWER = "[NOTES SO FAR — your own reasoning, which ended before you answered]"
_NOTES_TAIL = ("[END NOTES]\nAnswer the user now from these notes. If they do not settle it, "
               "say what you are unsure of.")
_OFF = {"0", "false", "no", "off"}
_WORD = re.compile(r"\S+")


def degenerate_tail(text: str) -> bool:
    """True when the tail of `text` is stuck repeating itself, the signature of a 4-bit
    sampling collapse (the same phrase or list item over and over). Cheap and
    deterministic: probe = the last 64 characters; degenerate when that exact probe
    occurs 5 or more times within the last 2,400. The chat cuts its answer stream with
    it (2026-07-10 trailer incident, P-099) and `Watch` cuts runaway reasoning with it."""
    if len(text) < 900:
        return False
    probe = text[-64:]
    if len(probe.strip()) < 12:
        return False
    return text[-REPEAT_WINDOW:].count(probe) >= 5


# ── Settings ─────────────────────────────────────────────────────────────────

def _section(cfg: Any) -> Dict[str, Any]:
    th = cfg.get("thinking") if isinstance(cfg, dict) else None
    return th if isinstance(th, dict) else {}


def _number(value: Any, default: float) -> float:
    """A number from a setting, or `default` for a bool, None or anything not numeric."""
    if isinstance(value, bool) or value is None:
        return default
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out if out == out else default   # NaN


def _clamp(value: Any, default: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, _number(value, default)))


def _budget(value: Any, default: int) -> int:
    """0 (thinking off) or BUDGET_MIN-CEILING."""
    v = int(_number(value, default))
    if v <= 0:
        return 0
    return max(BUDGET_MIN, min(CEILING, v))


def enabled(cfg: Any) -> bool:
    """The kill switch: env THINKING_PLAN_ENABLED=false or config thinking.enabled=false."""
    if os.environ.get("THINKING_PLAN_ENABLED", "").strip().lower() in _OFF:
        return False
    return _section(cfg).get("enabled", True) is not False


def _profile(name: str, cfg: Any) -> Dict[str, float]:
    base = dict(SAMPLING[name])
    own = _section(cfg).get("sampling")
    own = own.get(name) if isinstance(own, dict) else None
    if isinstance(own, dict):
        for k, (lo, hi) in SAMPLING_BOUNDS.items():
            if k in own:
                base[k] = _clamp(own[k], base[k], lo, hi)
    base["top_k"] = int(base["top_k"])
    return base


SPLASH_BUDGET_KEY = "thinking_token_budget"


def budget_key(model: Optional[str], cfg: Optional[Dict[str, Any]] = None) -> str:
    """The request field the local server reads the thinking limit from. Splash accepts
    mlx-vlm's `thinking_budget` and silently ignores it."""
    import codec_models
    return SPLASH_BUDGET_KEY if codec_models.is_splash(model, cfg) else "thinking_budget"


# ── The plan ─────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Plan:
    """What one request to a native-thinking local model sends. `codec_llm` applies it
    over the caller's max_tokens, temperature, enable_thinking and sampling extras."""
    use: str
    enable_thinking: bool
    thinking_budget: int                 # 0 when thinking is off
    answer_tokens: Optional[int]         # None: the caller's own max_tokens
    temperature: Optional[float]         # None: the caller's own temperature
    sampling: Dict[str, Any] = field(default_factory=dict)
    answer_temperature: Optional[float] = None
    answer_sampling: Dict[str, Any] = field(default_factory=dict)
    loop_check: bool = True
    stall_ratio: float = STALL_RATIO
    decode_tps_floor: float = DECODE_TPS_FLOOR
    budget_key: str = "thinking_budget"  # Splash ignores this name; see SPLASH_BUDGET_KEY

    @property
    def max_tokens(self) -> Optional[int]:
        """Everything the model may generate: the budget plus the answer tokens."""
        if self.answer_tokens is None:
            return None
        return self.thinking_budget + self.answer_tokens

    def apply(self, payload: Dict[str, Any]) -> None:
        """Write the plan over a built chat/completions payload."""
        if self.max_tokens is not None:
            payload["max_tokens"] = self.max_tokens
        if self.temperature is not None:
            payload["temperature"] = self.temperature
        ctk = payload.get("chat_template_kwargs")
        payload["chat_template_kwargs"] = dict(ctk if isinstance(ctk, dict) else {},
                                               enable_thinking=self.enable_thinking)
        payload.pop("thinking_budget", None)
        payload.update(self.sampling)
        if self.enable_thinking:
            payload[self.budget_key] = self.thinking_budget   # top level: the server reads it there

    def second(self) -> "Plan":
        """The second call after a loop cut or an empty answer: thinking off, answer
        sampling, the use's answer tokens, no loop check."""
        return replace(self, enable_thinking=False, thinking_budget=0,
                       temperature=self.answer_temperature, sampling=dict(self.answer_sampling),
                       loop_check=False)

    def deadline_s(self, messages: List[Dict[str, Any]], timeout: float) -> float:
        """Prompt tokens / PROMPT_TPS + generated tokens / the decode floor, never shorter
        than the caller's own timeout."""
        chars = sum(len(str(m.get("content") or "")) for m in messages if isinstance(m, dict))
        need = chars / CHARS_PER_TOKEN / PROMPT_TPS + (self.max_tokens or 0) / self.decode_tps_floor
        return max(float(timeout), need)


def plan(use: str, model: Optional[str], cfg: Optional[Dict[str, Any]] = None,
         on_cloud: bool = False, answer_tokens: Optional[int] = None) -> Optional[Plan]:
    """The plan for one request, or None (send what was sent before the plan existed).

    `cfg` is the caller's config.json as just read (None: read it now). `answer_tokens`
    is the caller's own answer limit (the chat's `chat.max_tokens`); the use's
    `thinking.uses.<use>.answer_tokens` overrides it."""
    if use not in USES:
        log.warning("unknown thinking use %r", use)
        return None
    if on_cloud or not isinstance(model, str) or not model:
        return None
    if cfg is None:
        try:
            import codec_config
            cfg = codec_config.load_config()
        except Exception as e:
            log.debug("config read failed: %s", e)
            cfg = {}
    if not enabled(cfg):
        return None
    try:
        import codec_models
        if not codec_models.native_thinking(model, cfg):
            return None
        extras = codec_models.model_extras(model, cfg)
    except Exception as e:
        log.debug("model lookup failed: %s", e)
        return None
    if extras.get("no_think"):
        return None
    model_sampling = extras.get("sampling") if isinstance(extras.get("sampling"), dict) else {}

    th = _section(cfg)
    row = USES[use]
    uses = th.get("uses") if isinstance(th.get("uses"), dict) else {}
    own = uses.get(use) if isinstance(uses.get(use), dict) else {}
    default_budget = row["budget"]
    if use == "think" and "budget" not in own:
        # #651's setting keeps working: think.thinking_budget is the fallback.
        think = cfg.get("think") if isinstance(cfg.get("think"), dict) else {}
        if "thinking_budget" in think:
            default_budget = int(_number(think["thinking_budget"], default_budget))
    budget = _budget(own.get("budget", default_budget), default_budget)

    answer_default = answer_tokens if answer_tokens is not None else row["answer_tokens"]
    answer = None
    if "answer_tokens" in own or answer_default is not None:
        answer = int(_clamp(own.get("answer_tokens", answer_default),
                            answer_default if answer_default is not None else ANSWER_MAX,
                            ANSWER_MIN, ANSWER_MAX))

    profile = row["sampling"]
    if profile == "thinking" and budget == 0:
        profile = "answer"
    if profile == "exact":
        temperature, sampling = None, dict(model_sampling)
        answer_temperature, answer_sampling = None, dict(model_sampling)
    else:
        prof = _profile(profile, cfg)
        temperature = prof.pop("temperature")
        sampling = {**prof, **model_sampling}   # the model's own sampling still wins
        ans = _profile("answer", cfg)
        answer_temperature = ans.pop("temperature")
        answer_sampling = {**ans, **model_sampling}

    return Plan(
        use=use, enable_thinking=budget > 0, thinking_budget=budget, answer_tokens=answer,
        temperature=temperature, sampling=sampling,
        answer_temperature=answer_temperature, answer_sampling=answer_sampling,
        loop_check=budget > 0 and th.get("loop_check", True) is not False,
        stall_ratio=_clamp(th.get("stall_ratio"), STALL_RATIO, *STALL_RATIO_BOUNDS),
        decode_tps_floor=_clamp(th.get("decode_tps_floor"), DECODE_TPS_FLOOR, *DECODE_TPS_BOUNDS),
        budget_key=budget_key(model, cfg),
    )


# ── The loop check on the reasoning stream ───────────────────────────────────

def _stalled(text: str, ratio: float) -> Optional[int]:
    """Where the last STALL_WORDS words start in `text` when the distinct share of their
    STALL_NGRAM-word sequences is under `ratio`, else None."""
    offset = max(0, len(text) - STALL_WORDS * 16)
    found = list(_WORD.finditer(text, offset))[-STALL_WORDS:]
    if len(found) < STALL_WORDS // 2:
        return None
    words = [m.group(0) for m in found]
    grams = [tuple(words[i:i + STALL_NGRAM]) for i in range(len(words) - STALL_NGRAM + 1)]
    if not grams or len(set(grams)) / len(grams) >= ratio:
        return None
    return found[0].start()


def _loop_start(text: str) -> int:
    """Where a repeat loop began: the period is the distance between the last two
    places the 64-character probe occurs; walk back one period at a time while the
    text before repeats the text after."""
    probe = text[-64:]
    last = text.rfind(probe)
    prev = text.rfind(probe, 0, last + len(probe) - 1)
    period = last - prev if prev >= 0 else 0
    if period <= 0:
        return text.find(probe, max(0, len(text) - REPEAT_WINDOW))
    start = prev
    while start - period >= 0 and text[start - period:start] == text[start:start + period]:
        start -= period
    return start


class Watch:
    """Follows one streamed reply for `codec_llm.stream`: the reasoning (for the loop
    check and the notes), whether an answer started, and why a second call is needed."""

    def __init__(self, plan_: Plan):
        self.plan = plan_
        self.applied = False          # the plan went out (a local request)
        self.parts: List[str] = []
        self.tokens = 0               # reasoning deltas, about one token each
        self._since = 0
        self.content_seen = False
        self.signal: Optional[str] = None   # "repeat" or "stall" once cut
        self.loop_start: Optional[int] = None

    def text(self) -> str:
        return "".join(self.parts)

    def reasoning(self, delta: str) -> bool:
        """Take one reasoning delta; True when the stream must be cut now."""
        self.parts.append(delta)
        self.tokens += 1
        self._since += 1
        if not self.plan.loop_check or self.signal or self._since < LOOP_CHECK_EVERY:
            return False
        self._since = 0
        text = self.text()
        tail = text[-REPEAT_WINDOW:]
        if degenerate_tail(tail):
            self.signal = "repeat"
            self.loop_start = _loop_start(text)
            return True
        if self.tokens >= STALL_MIN_TOKENS:
            start = _stalled(text, self.plan.stall_ratio)
            if start is not None:
                self.signal = "stall"
                self.loop_start = start
                return True
        return False

    def notes(self) -> str:
        """The reasoning to hand the second call: up to where the loop began, at most
        NOTES_MAX_CHARS, cut on a sentence. An excerpt, not a model-written summary."""
        text = self.text()
        if self.loop_start is not None:
            before = text[:self.loop_start]
            if len(before.strip()) >= 200:
                return _tail_excerpt(before)
            return _head_excerpt(text)   # it went in circles from the start
        return _tail_excerpt(text)


_ENDS = (". ", ".\n", "? ", "?\n", "! ", "!\n", "\n\n")


def _tail_excerpt(text: str) -> str:
    text = text.strip()
    if len(text) <= NOTES_MAX_CHARS:
        return text
    cut = text[-NOTES_MAX_CHARS:]
    hits = [cut.find(e) for e in _ENDS if 0 <= cut.find(e) < 600]
    return cut[min(hits) + 2:].strip() if hits else cut.strip()


def _head_excerpt(text: str) -> str:
    text = text.strip()
    if len(text) <= NOTES_MAX_CHARS:
        return text
    cut = text[:NOTES_MAX_CHARS]
    end = max(cut.rfind(e) for e in _ENDS)
    return cut[:end + 1].strip() if end > NOTES_MAX_CHARS // 2 else cut.strip()


def with_notes(messages: List[Dict[str, Any]], notes: str, reason: str) -> List[Dict[str, Any]]:
    """The second call's messages: the same conversation with a notes block at the end
    of the system prompt (a system message anywhere but first makes Qwen templates
    refuse the request). Without notes, only the instruction to answer now."""
    head = _NOTES_HEAD_NO_ANSWER if reason == "no_answer" else _NOTES_HEAD
    block = (head + "\n" + notes + "\n" + _NOTES_TAIL) if notes.strip() else \
        "Answer the user now, directly."
    out = [dict(m) for m in messages]
    if out and out[0].get("role") == "system":
        out[0]["content"] = str(out[0].get("content") or "") + "\n\n" + block
    else:
        out.insert(0, {"role": "system", "content": block})
    return out


# ── Audit (metadata only: never reasoning or answer text) ────────────────────

def _correlation_id() -> Optional[str]:
    try:
        import codec_audit
        return (codec_audit._correlation_id_var.get()
                or codec_audit._voice_correlation_id_var.get())
    except Exception:
        return None


def audit_loop_cut(watch: Watch) -> None:
    _emit("thinking_loop_cut", "Runaway thinking cut", {
        "use": watch.plan.use, "signal": watch.signal,
        "reasoning_tokens": watch.tokens, "budget": watch.plan.thinking_budget})


def audit_no_answer(watch: Watch, recovered: bool) -> None:
    _emit("thinking_no_answer", "Thinking ended with no answer", {
        "use": watch.plan.use, "reasoning_tokens": watch.tokens,
        "budget": watch.plan.thinking_budget, "max_tokens": watch.plan.max_tokens,
        "recovered": bool(recovered)})


def _emit(event: str, message: str, extra: Dict[str, Any]) -> None:
    try:
        from codec_audit import log_event
        log_event(event, "codec-thinking", message, extra, level="warning",
                  outcome="warning", correlation_id=_correlation_id())
    except Exception as e:
        log.debug("audit failed: %s", e)
