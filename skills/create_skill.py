"""CODEC Skill: Create New Skills by Voice

Security: Generated code is staged for human review via the dashboard
review gate. Code is NEVER written to disk without approval.
"""
SKILL_NAME = "create_skill"
SKILL_DESCRIPTION = "Create new CODEC skills by describing what you want"
SKILL_MCP_EXPOSE = True
SKILL_TRIGGERS = ["create a skill", "make a skill", "new skill", "build a skill",
                   "create skill", "write a skill", "add a skill"]
import os
import sys
import requests
import json
import logging
import re

# Ensure the repo root is importable regardless of the caller's sys.path state
# (mirrors the proven pattern in health_check.py / notification_reader.py). The
# MCP daemon already puts the repo on sys.path, but a sandboxed subprocess or a
# future caller may not — and this module's `from codec_keychain import ...`
# below MUST resolve or the review POST silently loses its auth token.
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import codec_portable

log = logging.getLogger("codec")

SKILLS_DIR = os.path.expanduser("~/.codec/skills")
from codec_config_path import config_path  # where config.json is (CODEC_CONFIG_PATH in tests)

# Dangerous patterns that must NEVER appear in generated skill code
BLOCKED_IN_SKILLS = [
    "os.system(", "subprocess.call(", "subprocess.run(", "subprocess.Popen(",
    "eval(", "exec(", "__import__", "importlib", "shutil.rmtree",
    "open('/etc", "open('/dev", "ctypes", "os.remove(", "os.unlink(",
    "os.rmdir(", "shutil.move(", "open('/tmp",
]


_URL_IN_CODE_RE = re.compile(r"https?://([A-Za-z0-9.\-]+)")

# Hosts that are obviously placeholders rather than a claim about the world.
_PLACEHOLDER_HOSTS = ("example.com", "example.org", "localhost", "127.0.0.1",
                      "your-api.com", "api.example.com")


def _unresolvable_hosts(code):
    """Hostnames the generated code calls that DO NOT EXIST.

    The model can invent an endpoint that reads perfectly: asked for a
    moon-phase skill it wrote `https://api.moon.ph/v1/moon`, which resolves to
    nothing. The code compiled, passed every safety check, looked plausible in
    review — and failed 100% of the time it ran.

    A prompt rule alone can't catch this; the only honest check is to ask the
    world. DNS resolution is the cheapest one that exists and it is decisive:
    if the hostname doesn't resolve, the model made it up.

    Deliberately narrow — DNS failure only. A host that resolves but 404s, rate
    limits, or blocks us is a live-service question, not a fabrication, and is
    not this gate's business. Returns [] when offline (no DNS at all) so a
    flight-mode laptop can't fail every skill.
    """
    import socket
    hosts = {h.lower() for h in _URL_IN_CODE_RE.findall(code or "")}
    hosts = {h for h in hosts if h not in _PLACEHOLDER_HOSTS}
    if not hosts:
        return []
    # Are we online at all? If not, this check can't mean anything.
    try:
        socket.getaddrinfo("one.one.one.one", 443)
    except OSError:
        log.info("create_skill: skipping URL check — no DNS (offline)")
        return []
    bad = []
    for h in sorted(hosts):
        try:
            socket.getaddrinfo(h, 443)
        except OSError:
            bad.append(h)
    return bad


def _validate_skill_code(code):
    """Validate generated skill code for safety and correctness.
    Returns (ok: bool, error_message: str)."""
    # Must contain required skill metadata
    if "SKILL_NAME" not in code or "def run(" not in code:
        return False, "Generated code doesn't look like a valid skill (missing SKILL_NAME or def run)."

    # Must contain SKILL_DESCRIPTION
    if "SKILL_DESCRIPTION" not in code:
        return False, "Generated code missing SKILL_DESCRIPTION."

    # Block dangerous patterns in generated code
    code_lower = code.lower()
    for blocked in BLOCKED_IN_SKILLS:
        if blocked.lower() in code_lower:
            return False, f"Blocked dangerous pattern in generated code: {blocked}"

    # Must compile
    try:
        compile(code, "<generated_skill>", "exec")
    except SyntaxError as e:
        return False, f"Generated code has a syntax error: {e}. Try describing the skill differently."

    # Artifact over confidence: refuse code that calls a host which doesn't
    # exist. This is the only check here that asks the world instead of reading
    # the text, and it's the one that catches an invented endpoint.
    try:
        bad = _unresolvable_hosts(code)
    except Exception as e:                      # never fail a skill on a checker bug
        log.warning("create_skill: URL check errored, skipping: %s", e)
        bad = []
    if bad:
        hosts = ", ".join(bad)
        return False, (
            f"The generated skill calls a host that does not exist: {hosts}. "
            f"That endpoint was invented, so the skill would fail every time it "
            f"ran. Ask again and say the skill must compute the answer locally "
            f"with the standard library, or name the real API to use."
        )

    return True, ""


def run(task, app="", ctx=""):
    # Extract what the skill should do
    description = task.lower()
    for remove in ["create a skill", "make a skill", "new skill", "build a skill",
                    "create skill", "write a skill", "add a skill", "that", "to", "for", "please", "can you"]:
        description = description.replace(remove, "")
    description = description.strip()
    if not description or len(description) < 5:
        return "What should the skill do? Try: create a skill that checks bitcoin price"

    # Load LLM config
    cfg = {}
    if os.path.exists(config_path()):
        with open(config_path()) as f: cfg = json.load(f)

    base_url = cfg.get("llm_base_url", "http://localhost:8083/v1")
    model = cfg.get("llm_model", "")
    # PR-2B (D-15 partial): llm_api_key from Keychain.
    try:
        from codec_config import get_llm_api_key as _kc_get_llm
        api_key = _kc_get_llm()
    except Exception:
        api_key = cfg.get("llm_api_key", "")
    kwargs = cfg.get("llm_kwargs", {})

    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = "Bearer " + api_key

    prompt = f"""Write a CODEC skill Python file. Follow this EXACT format:

\"\"\"CODEC Skill: [Name]\"\"\"
SKILL_NAME = "[lowercase_name]"
SKILL_DESCRIPTION = "[one line description]"
SKILL_MCP_EXPOSE = True
SKILL_TRIGGERS = ["trigger phrase 1", "trigger phrase 2", "trigger phrase 3"]

def run(task, app="", ctx=""):
    # Your code here
    return "Response string spoken back to user"

RULES:
- ONLY output the Python code, nothing else
- No markdown, no backticks, no explanation
- The run() function must return a string
- Keep it simple and functional
- SKILL_NAME must be lowercase with underscores only
- Do NOT use subprocess, os.system, eval, exec, or __import__

NETWORK — this is the most important rule:
- PREFER computing the answer locally with the Python standard library
  (math, datetime, statistics, json, re, ...). Most things people ask for —
  dates, moon phases, conversions, formatting, sums, timers — are pure
  computation and need no network at all.
- NEVER invent an API URL. Do not guess a hostname or an endpoint path. If you
  are not CERTAIN a public endpoint exists at exactly that URL, do not call it.
  A skill that calls a made-up endpoint fails every single time it runs, and
  looks like the skill is broken.
- Only use `requests` when the data genuinely cannot be computed locally (live
  weather, prices, news) AND you are certain of the real endpoint.

The skill should: {description}"""

    try:
        # A-12 (PR-3E-skills-misc): codec_llm.call (never-raise → "" → fallback;
        # <think> strip built in). kwargs passed through (matches payload.update).
        import codec_llm
        code = codec_llm.call(
            [{"role": "user", "content": prompt}],
            base_url=base_url, model=model, api_key=api_key,
            max_tokens=1000, temperature=0.3, extra_kwargs=kwargs, timeout=60,
        )
        if not code:
            return "Failed to generate skill. LLM returned error."
        # Clean up any markdown
        code = code.replace("```python", "").replace("```", "").strip()

        # Validate safety and correctness BEFORE anything else
        ok, err = _validate_skill_code(code)
        if not ok:
            return err

        # Extract skill name from generated code
        name_match = re.search(r'SKILL_NAME\s*=\s*["\'](\w+)["\']', code)
        if not name_match:
            return "Could not determine skill name from generated code."

        skill_name = name_match.group(1)
        filepath = os.path.join(SKILLS_DIR, f"{skill_name}.py")

        if os.path.exists(filepath):
            return f"Skill {skill_name} already exists. Delete it first or choose a different name."

        # ── ROUTE THROUGH REVIEW GATE ──
        # Stage for human review via dashboard API — NEVER write directly to disk.
        # The review endpoint sits behind AuthMiddleware (PR-2D): internal callers
        # must present the per-process HMAC token or the request 401s. Without this
        # header, create_skill over MCP/voice got "Not authenticated".
        try:
            _ipc_token = ""
            try:
                from codec_keychain import get_internal_token
                _ipc_token = get_internal_token() or ""
            except Exception as _tok_err:
                # NEVER swallow this silently: an empty token makes the review
                # POST 401 with a misleading "review gate returned error", which
                # is exactly what turned beat-24's one-line auth miss into a
                # multi-hour debug. Make the failure visible in the logs.
                log.warning(
                    "create_skill: internal IPC token fetch failed (%s: %s) — "
                    "review POST will 401",
                    type(_tok_err).__name__, _tok_err,
                )
            review_resp = requests.post(
                "http://127.0.0.1:8090/api/skill/review" if codec_portable.WINDOWS   # "localhost" waits for ::1 first
                else "http://localhost:8090/api/skill/review",
                json={"code": code, "filename": f"{skill_name}.py"},
                headers={"x-internal-token": _ipc_token},
                timeout=10,
            )
            if review_resp.status_code == 200:
                review_id = review_resp.json().get("review_id", "?")
                return (
                    f"Skill '{skill_name}' generated and staged for review (ID: {review_id}). "
                    f"Open the Dashboard → Skills to review and approve it before it becomes active."
                )
            else:
                # Surface the empty-token case explicitly so the next operator
                # isn't misled by a bare "Not authenticated" from the gate.
                _hint = (
                    " (internal auth token was empty — check codec_keychain / "
                    "repo on sys.path)" if not _ipc_token else ""
                )
                return (
                    f"Skill generated but review gate returned error: "
                    f"{review_resp.text[:100]}{_hint}"
                )
        except requests.ConnectionError:
            return (
                f"Skill '{skill_name}' generated but dashboard is unreachable for review. "
                f"Start the dashboard and use /api/skill/review to submit it manually."
            )

    except Exception as e:
        return f"Error creating skill: {e}"
