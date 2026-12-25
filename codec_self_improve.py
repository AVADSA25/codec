"""CODEC Self-Improvement — gap analyzer (legacy nightly + Phase 1 Step 4 plugin).

Replays an audit.log day. For every high-signal gap, asks Qwen to DRAFT
a proposal for a new or improved skill. Proposals are staged in
~/.codec/skill_proposals/ for human review — NEVER auto-deployed.

Signals detected:
  1. Unknown-tool calls (Claude tried a tool name that doesn't exist) —
     strong signal the user wants capability X but CODEC can't do it yet.
  2. Repeatedly failing tools (≥5 calls, ≥40% error rate) — candidate for
     rewrite or wrapper.
  3. Repeated timeouts on same tool (≥3) — candidate for async/retry wrapper.
  4. Replies the owner thumbed down (P2.7 chat_feedback events) — a skill with
     ≥3 thumbs-down in the day is a candidate for an improved version.

Output: one markdown file per proposal at
   ~/.codec/skill_proposals/YYYY-MM-DD/<name>.md
containing: rationale, example failing calls, proposed code, validation status.

Safety:
  - Generated code is validated via codec_config.is_dangerous_skill_code
  - Limit: 3 proposals per run (MAX_PROPOSALS_PER_RUN)
  - Never writes to skills/ directly — review via scripts/promote_skill.py

────────────────────────────────────────────────────────────────────────
Two trigger paths share this module's helpers:
────────────────────────────────────────────────────────────────────────

[1] Legacy nightly / on-demand path — `run_once(target_date)`.
    Invoked via:
      - CLI:    `python3 codec_self_improve.py [YYYY-MM-DD]`
      - skill:  `skills/self_improve.py` → `run_once(date)`
      - autopilot trigger (if `~/.codec/autopilot.json` enables it)
    Unchanged behavior. Tests + import paths preserved.

[2] Plugin path — `plugins/self_improve.py` (Phase 1 Step 4).
    Registers post_tool / on_error / on_operation_end hooks. Captures
    every tool fire as a signal in an in-memory ring buffer; on each
    operation-end, snapshots the buffer and runs the SAME helpers
    (_find_gaps, _draft_skill, _validate, _write_proposal) in a
    daemon thread. Same proposals end up in the same directory —
    only the trigger changes.

The plugin path is ADDITIVE. Both paths can run simultaneously; they
share the same per-day proposal directory. Disable the plugin path
via `SELF_IMPROVE_PLUGIN_ENABLED=false` or by removing
`~/.codec/plugins/self_improve.py`.

────────────────────────────────────────────────────────────────────────
Public test surface (used by both tests/test_self_improve_plugin.py
and any future tests/test_self_improve.py):
────────────────────────────────────────────────────────────────────────
  _existing_skill_names() -> set[str]
  _load_audit_for(date_str) -> list[dict]
  _find_gaps(records, existing) -> list[gap_dict]
  _draft_skill(gap) -> tuple[name, code, raw] | None
  _validate(code) -> tuple[ok: bool, reason: str]
  _write_proposal(out_dir, name, code, gap, ok, why) -> None
  run_once(target_date=None) -> str

  MAX_PROPOSALS_PER_RUN, _GAP_KIND_TO_SIGNAL, _PROPOSALS_ROOT — module
  constants exposed for the plugin and tests.

These are deliberately named with leading underscore to signal they're
internal-API-but-stable: the plugin imports them and tests assert on
them, so renames are breaking changes.

Run (legacy path): python3 codec_self_improve.py
"""
from __future__ import annotations

import json
import os
import re
import secrets
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone, timedelta
from pathlib import Path

_REPO = Path(__file__).resolve().parent
sys.path.insert(0, str(_REPO))

import codec_portable
from codec_config import SKILLS_DIR, USER_SKILLS_DIR, is_dangerous_skill_code

try:
    from codec_audit import log_event as _si_log_event
except ImportError:  # pragma: no cover
    def _si_log_event(*a, **kw):  # type: ignore[no-redef]
        pass

_CODEC = Path(os.path.expanduser("~/.codec"))
_PROPOSALS_ROOT = _CODEC / "skill_proposals"
_PROPOSALS_ROOT.mkdir(parents=True, exist_ok=True)

MAX_PROPOSALS_PER_RUN = 3

# Map gap-kind → signal_type (per design §1.2)
_GAP_KIND_TO_SIGNAL = {
    "missing_tool":   "unknown_tool",
    "unreliable_tool": "failing_tool",
    "timeout_prone": "timeout_tool",
    "disliked_tool": "thumbs_down",
}


def _existing_skill_names() -> set[str]:
    out = set()
    # Built-ins and the owner's folder (approved skills): never propose what is already there.
    for f in [*Path(SKILLS_DIR).glob("*.py"), *Path(USER_SKILLS_DIR).glob("*.py")]:
        if f.name.startswith("_") or f.name == "codec.py":
            continue
        out.add(f.stem)
        # Also pick up explicit SKILL_NAME
        m = re.search(r'^SKILL_NAME\s*=\s*["\'](.+?)["\']', f.read_text(), re.MULTILINE)
        if m:
            out.add(m.group(1))
    return out


def _load_audit_for(date_str: str) -> list[dict]:
    paths = [_CODEC / f"audit.log.{date_str}"]
    # Also include today's live log when the date_str is today
    if date_str == datetime.now(timezone.utc).date().isoformat():
        paths.append(_CODEC / "audit.log")
    out = []
    for p in paths:
        if not p.exists():
            continue
        for line in p.read_text(errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except Exception:
                continue
    return out


def _find_gaps(records: list[dict], existing: set[str]) -> list[dict]:
    """Return list of gap descriptors, each a dict with kind/tool/count/examples."""
    by_tool: dict[str, list[dict]] = defaultdict(list)
    feedback = [r for r in records if r.get("event") == "chat_feedback"]
    for r in records:
        if r.get("event") == "chat_feedback":
            continue  # a rating is not a tool call
        if str(r.get("tool") or "").startswith("vibe:"):
            continue  # a Vibe agent tool (P-067): not a skill, so no skill proposal can stand in for it
        by_tool[r.get("tool", "unknown")].append(r)

    gaps = []

    # Kind 1: unknown tool name called
    unknown_tool_calls = Counter()
    for tool in by_tool:
        if tool and tool != "unknown" and tool not in existing:
            unknown_tool_calls[tool] = len(by_tool[tool])
    for tool, count in unknown_tool_calls.most_common():
        if count >= 2:
            gaps.append({
                "kind": "missing_tool",
                "tool": tool,
                "count": count,
                "examples": [
                    {"ts": r.get("ts"), "error": r.get("error_type")}
                    for r in by_tool[tool][:3]
                ],
            })

    # Kind 2: high-error rate
    for tool, rs in by_tool.items():
        if tool in ("unknown", ""):
            continue
        n = len(rs)
        errors = [r for r in rs if r.get("outcome") in ("error", "timeout")]
        if n >= 5 and len(errors) / n >= 0.4:
            gaps.append({
                "kind": "unreliable_tool",
                "tool": tool,
                "count": len(errors),
                "total": n,
                "examples": [
                    {"ts": r.get("ts"), "error": r.get("error_type"),
                     "outcome": r.get("outcome")}
                    for r in errors[:3]
                ],
            })

    # Kind 3: repeat timeouts
    for tool, rs in by_tool.items():
        tos = [r for r in rs if r.get("outcome") == "timeout"]
        if len(tos) >= 3:
            gaps.append({
                "kind": "timeout_prone",
                "tool": tool,
                "count": len(tos),
                "examples": [{"ts": r.get("ts")} for r in tos[:3]],
            })

    # Kind 4: replies the owner thumbed down, by the skill that produced them
    # (the last rating per reply counts: a change of mind replaces the earlier one)
    latest: dict[str, dict] = {}
    for i, r in enumerate(feedback):
        latest[(r.get("extra") or {}).get("reply") or f"#{i}"] = r
    downs: dict[str, list[dict]] = defaultdict(list)
    for r in latest.values():
        extra = r.get("extra") or {}
        if extra.get("rating") == "down" and extra.get("skill"):
            downs[extra["skill"]].append(r)
    for tool, rs in sorted(downs.items(), key=lambda kv: -len(kv[1])):
        if len(rs) >= 3:
            gaps.append({
                "kind": "disliked_tool",
                "tool": tool,
                "count": len(rs),
                "examples": [{"ts": r.get("ts"), "reason": (r.get("extra") or {}).get("reason", "")}
                             for r in rs[:3]],
            })

    return gaps[:MAX_PROPOSALS_PER_RUN]


_DRAFT_PROMPT = """You are drafting a CODEC skill proposal. Output MUST be valid Python.

Gap detected:
  Kind:     {kind}
  Tool:     {tool}
  Evidence: {evidence}

Write a complete CODEC skill file that addresses this gap.

Required structure:
    \"\"\"CODEC Skill: <Name>\"\"\"
    SKILL_NAME = "<snake_case_name>"
    SKILL_DESCRIPTION = "<one sentence, starts with a verb>"
    SKILL_TRIGGERS = ["<phrase>", "<phrase>"]
    SKILL_MCP_EXPOSE = True

    # imports — stdlib + requests ONLY. No os.system, subprocess, eval, exec.

    def run(task: str, context: str = "") -> str:
        # implementation — return a string
        ...

Rules:
- NO subprocess, os.system, eval, exec, __import__, ctypes, shutil.rmtree
- Timeouts on any network call (<=10s)
- Handle errors gracefully — return "<skill> failed: <reason>" rather than raising
- Keep under 80 lines
- If addressing a missing_tool gap, infer intent from the tool name
- If addressing an unreliable_tool gap, wrap with retries + better error messages
- If addressing timeout_prone, add async/shorter timeouts + clearer failure modes
- If addressing disliked_tool, the owner rated its replies down (reasons: wrong,
  too_long, no_data) — make the output more accurate, shorter, or use the data it was given

Output ONLY the Python code, no fences, no commentary."""


def _draft_skill(gap: dict) -> tuple[str, str, str] | None:
    """Ask Qwen to draft a skill. Returns (suggested_name, code, raw) or None."""
    evidence = json.dumps(gap.get("examples", []), default=str)[:400]
    prompt = _DRAFT_PROMPT.format(
        kind=gap["kind"], tool=gap["tool"], evidence=evidence
    )
    try:
        # A-12 (PR-3E-skills-misc): codec_llm.call (retries=2 ~ the old retry_post
        # max_attempts=2; content→reasoning fallback + <think> strip built in;
        # never-raises → "" on failure → return None below, as before).
        import codec_llm
        from codec_config import QWEN_BASE_URL, QWEN_MODEL   # here, not at the top: on Windows they change while CODEC runs
        raw = codec_llm.call(
            [{"role": "user", "content": prompt}],
            base_url=QWEN_BASE_URL, model=QWEN_MODEL,
            max_tokens=4000, temperature=0.3, timeout=120, retries=2,
        )
        if not raw:
            return None
    except Exception:
        return None

    # Strip fenced blocks (more tolerant)
    code = raw
    # Prefer content inside a ```python ... ``` block if present
    fenced = re.search(r"```(?:python)?\s*\n(.+?)\n```", code, re.DOTALL)
    if fenced:
        code = fenced.group(1).strip()
    else:
        # Strip stray fence lines anywhere
        code = re.sub(r"^```.*$", "", code, flags=re.MULTILINE).strip()

    # SKILL_NAME anywhere in text (not anchored)
    m = re.search(r'SKILL_NAME\s*=\s*["\'](.+?)["\']', code)
    if not m:
        return ("__unparseable__", code, raw)
    return (_file_name(m.group(1)) if codec_portable.WINDOWS else m.group(1), code, raw)


def _file_name(name: str) -> str:
    """The model's skill name as a name Windows takes for a file (no colon, no slash, not "con" or "nul")."""
    import codec_winpaths
    name = re.sub(r"[^\w-]", "_", name)
    return "skill_" + name if codec_winpaths.problem(name + ".py") else name


def _validate(code: str) -> tuple[bool, str]:
    """Layered check: must compile, must not match dangerous patterns.

    Uses strict=True: these proposals are autonomously LLM-generated (no explicit user
    intent), so the stricter denylist (raw network / serialization / open) applies. Users
    who genuinely want an HTTP/file skill create it deliberately via create_skill → review.
    """
    try:
        compile(code, "<proposal>", "exec")
    except SyntaxError as e:
        return False, f"SyntaxError: {e}"
    dangerous, reason = is_dangerous_skill_code(code, strict=True)
    if dangerous:
        return False, reason
    if "def run(" not in code or "SKILL_NAME" not in code or "SKILL_DESCRIPTION" not in code:
        return False, "Missing required skill metadata"
    return True, ""


def _write_proposal(out_dir: Path, name: str, code: str, gap: dict, ok: bool, why: str):
    out_dir.mkdir(parents=True, exist_ok=True)
    md = out_dir / f"{name}.md"
    py = out_dir / f"{name}.py"
    py.write_text(code)
    md.write_text(
        f"# Proposal: `{name}`\n\n"
        f"**Generated:** {datetime.now(timezone.utc).isoformat(timespec='seconds')}\n"
        f"**Gap kind:** {gap['kind']}\n"
        f"**Triggering tool:** {gap['tool']}\n"
        f"**Signal count:** {gap.get('count')}\n\n"
        f"## Validation\n\n"
        f"- Status: {'✅ PASSED' if ok else '❌ REJECTED'}\n"
        f"- Reason: {why or 'clean'}\n\n"
        f"## Evidence\n\n"
        f"```json\n{json.dumps(gap.get('examples', []), indent=2, default=str)}\n```\n\n"
        f"## Proposed code\n\n"
        f"See `{name}.py` (next to this file).\n\n"
        f"## To accept\n\n"
        f"Open Settings > Learning in CODEC, Review it, then Approve and install.\n"
        + ("" if codec_portable.WINDOWS else
           f"(Or, in a terminal: `python3 scripts/promote_skill.py {name}`.)\n")
    )


def run_once(target_date: str | None = None) -> str:
    if target_date is None:
        target_date = (datetime.now(timezone.utc) - timedelta(days=1)).date().isoformat()

    # One correlation_id per nightly run. Every skill_proposal_staged emit
    # below shares this ID so the analyzer can bucket the run.
    run_cid = secrets.token_hex(6)

    out_dir = _PROPOSALS_ROOT / target_date
    records = _load_audit_for(target_date)
    if not records:
        return f"No audit records for {target_date} — nothing to analyze."

    existing = _existing_skill_names()
    gaps = _find_gaps(records, existing)
    if not gaps:
        return f"[{target_date}] No gaps detected in {len(records)} records — all systems nominal."

    written = []
    unparseable_n = 0
    for gap in gaps:
        drafted = _draft_skill(gap)
        if drafted is None:
            continue
        name, code, raw = drafted
        if name == "__unparseable__":
            unparseable_n += 1
            out_dir.mkdir(parents=True, exist_ok=True)
            dbg = out_dir / f"__unparseable_{unparseable_n}.txt"
            dbg.write_text(
                f"Gap: {json.dumps(gap, default=str, indent=2)}\n\n"
                f"--- RAW LLM OUTPUT ---\n{raw}\n"
            )
            written.append((f"__unparseable_{unparseable_n}", False))
            continue
        if name in existing:
            name = f"{name}_v2"
        ok, why = _validate(code)
        _write_proposal(out_dir, name, code, gap, ok, why)
        written.append((name, ok))
        # skill_proposal_staged emit — one per proposal, sharing run_cid.
        try:
            signal_type = _GAP_KIND_TO_SIGNAL.get(gap.get("kind", ""), "unknown")
            _si_log_event(
                "skill_proposal_staged", "codec-self-improve",
                f"Proposal staged: {name}",
                outcome="ok" if ok else "warning",
                level="info" if ok else "warning",
                extra={
                    "proposal_path": str((out_dir / f"{name}.md").resolve()),
                    "skill_name": name,
                    "signal_type": signal_type,
                    "validation_passed": ok,
                    "validation_reason": (why or "clean")[:200],
                    "target_date": target_date,
                },
                correlation_id=run_cid,
            )
        except Exception:
            pass

    lines = [f"[{target_date}] Analyzed {len(records)} records, {len(gaps)} gaps, drafted {len(written)} proposal(s):"]
    for name, ok in written:
        lines.append(f"  {'✓' if ok else '✗'} {name}")
    if codec_portable.WINDOWS:
        lines.append("\nReview them in Settings > Learning.")
        return "\n".join(lines)
    lines.append(f"\nReview: ls {out_dir}")
    lines.append("Promote: python3 scripts/promote_skill.py <name>")
    return "\n".join(lines)


if __name__ == "__main__":
    print(run_once(sys.argv[1] if len(sys.argv) > 1 else None))
