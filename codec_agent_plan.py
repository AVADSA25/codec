"""CODEC Phase 3 Step 8 — Plan + Permission Contract.

When user drops a project, this module:
  1. Drafts a structured plan via Qwen-3.6 (local LLM).
  2. Validates skills_needed against codec_skill_registry.
  3. Auto-approves items already in the global allowlist.
  4. Persists to ~/.codec/agents/<id>/ with atomic tmp+rename writes.
  5. Surfaces the plan + permission manifest via the FastAPI router in
     routes/agents.py so the PWA can show approve/edit/reject UI.

Step 8 ships planning ONLY — no execution. Step 9 (codec_agent_runner.py)
will pick up status=approved plans and run them.

Reuses:
  - codec_audit.audit() — Step 1 envelope, paired correlation_id
  - codec_skill_registry.SkillRegistry — skill validation
  - codec_ask_user.ask — clarifying questions for vague descriptions

See docs/PHASE3-BLUEPRINT.md §2 for design rationale.
"""
from __future__ import annotations

import hashlib
import json
import logging
import ntpath
import os
import re
import secrets
from dataclasses import dataclass, field, asdict, fields as _dc_fields
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

import codec_portable
import codec_winpaths
from codec_config_path import config_path  # where config.json is (CODEC_CONFIG_PATH in tests)

log = logging.getLogger("codec_agent_plan")

# Audit event names — mirror codec_audit constants (single source of truth).
# Imported at module level so emit sites use the constants and any rename in
# codec_audit will fail loudly here at import time rather than silently drift.
try:
    from codec_audit import (  # noqa: E402
        AGENT_PLAN_DRAFTED,
        AGENT_PLAN_APPROVED,
        AGENT_PLAN_REJECTED,
        AGENT_PLAN_REVISED,
        AGENT_GLOBAL_GRANT_ADDED,
        AGENT_GLOBAL_GRANT_REMOVED,
    )
except ImportError:
    # codec_audit not on path during isolated test collection — fall back to
    # the canonical strings so import doesn't break.
    AGENT_PLAN_DRAFTED = "agent_plan_drafted"
    AGENT_PLAN_APPROVED = "agent_plan_approved"
    AGENT_PLAN_REJECTED = "agent_plan_rejected"
    AGENT_PLAN_REVISED = "agent_plan_revised"
    AGENT_GLOBAL_GRANT_ADDED = "agent_global_grant_added"
    AGENT_GLOBAL_GRANT_REMOVED = "agent_global_grant_removed"

# ── Storage paths (overridable for tests) ─────────────────────────────────────
_CODEC_DIR = Path(os.path.expanduser("~/.codec"))
_AGENTS_DIR = _CODEC_DIR / "agents"
_GLOBAL_GRANTS_PATH = _CODEC_DIR / "agent_global_grants.json"
# Phase 3.5: human-browseable project folder root (Claude Code-style).
# Each agent gets ~/codec-projects/<slugified-title>/ on creation, openable
# in any IDE. Override via ~/.codec/config.json:agents.project_root_dir
# or env CODEC_PROJECT_ROOT_DIR.
_PROJECT_ROOT = Path(codec_winpaths.expand(
    os.environ.get("CODEC_PROJECT_ROOT_DIR", "") or "~/codec-projects"
))

# ── Schema constants ──────────────────────────────────────────────────────────
PLAN_SCHEMA_VERSION = 1
GLOBAL_GRANTS_SCHEMA_VERSION = 1
# B-13: per-agent grants.json carries a real version constant (was a bare literal
# "schema": 1). Gives future grants migrations a home. NOTE: compute_grants_hash
# (B-4 tamper detection) hashes the loaded grants — whoever adds the first grants
# migration MUST re-sync the manifest grants_hash in the same change.
GRANTS_SCHEMA_VERSION = 1
DEFAULT_STEP_BUDGET_PER_CHECKPOINT = 60
MAX_CLARIFYING_ROUNDS = 3
MAX_PROJECT_SLUG_LEN = 50


# ── Dataclasses ───────────────────────────────────────────────────────────────
@dataclass
class Checkpoint:
    id: str
    title: str
    description: str
    skills_needed: List[str]
    expected_output: str
    step_budget: int = DEFAULT_STEP_BUDGET_PER_CHECKPOINT


@dataclass
class PermissionManifest:
    read_paths: List[str]
    write_paths: List[str]
    network_domains: List[str]
    skills: List[str]
    destructive_ops: List[str]


@dataclass
class Plan:
    schema: int
    agent_id: str
    goals: List[str]
    checkpoints: List[Checkpoint]
    permission_manifest: PermissionManifest
    estimated_duration_minutes: int
    assumptions: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema": self.schema,
            "agent_id": self.agent_id,
            "goals": list(self.goals),
            "checkpoints": [asdict(cp) for cp in self.checkpoints],
            "permission_manifest": asdict(self.permission_manifest),
            "estimated_duration_minutes": self.estimated_duration_minutes,
            "assumptions": list(self.assumptions),
        }


# B-13: ordered plan-schema migration ladder (analogue of codec_config._CONFIG_MIGRATIONS).
# Keyed by SOURCE version N → migrates a plan dict from vN to vN+1, setting d["schema"]=N+1.
# EMPTY at v1 (the first/only version). Without this ladder, plan_from_dict hard-rejected
# schema != current, so the first PLAN_SCHEMA_VERSION bump would brick every on-disk plan.
# To add v1→v2: write `def _migrate_plan_v1_to_v2(d): d["schema"]=2; ...; return d`,
# register `_PLAN_MIGRATIONS[1] = _migrate_plan_v1_to_v2`, then bump PLAN_SCHEMA_VERSION.
_PLAN_MIGRATIONS: Dict[int, Callable[[Dict[str, Any]], Dict[str, Any]]] = {}


def _migrate_plan_dict(d: Dict[str, Any]) -> Dict[str, Any]:
    """Walk the migration ladder so an older-schema plan dict is upgraded to
    PLAN_SCHEMA_VERSION before the strict check in plan_from_dict. A schema newer
    than we understand, or a gap in the ladder, leaves d unchanged → the caller's
    strict check then rejects it with a clear error (we never silently load a plan
    we couldn't actually migrate)."""
    ver = d.get("schema")
    if not isinstance(ver, int):
        return d
    while ver < PLAN_SCHEMA_VERSION and ver in _PLAN_MIGRATIONS:
        d = _PLAN_MIGRATIONS[ver](d)
        ver = int(d.get("schema", ver + 1))
    return d


# B-19: known dataclass fields, used to filter raw user/LLM JSON before splatting so an
# extra key (LLM emits e.g. "priority"; a malformed PWA payload) doesn't raise TypeError.
_CHECKPOINT_FIELDS = frozenset(f.name for f in _dc_fields(Checkpoint))
_MANIFEST_FIELDS = frozenset(f.name for f in _dc_fields(PermissionManifest))


def _checkpoint_from_dict(cp: Dict[str, Any]) -> Checkpoint:
    return Checkpoint(**{k: v for k, v in cp.items() if k in _CHECKPOINT_FIELDS})


def _manifest_from_dict(m: Dict[str, Any]) -> PermissionManifest:
    return PermissionManifest(**{k: v for k, v in m.items() if k in _MANIFEST_FIELDS})


def plan_from_dict(d: Dict[str, Any]) -> Plan:
    """Inverse of Plan.to_dict. Runs the B-13 migration ladder first, then the strict
    schema check, then field-filtered (B-19) dataclass construction. Raises ValueError
    on an unsupported schema OR a malformed structure (never a bare TypeError)."""
    d = _migrate_plan_dict(d)
    if d.get("schema") != PLAN_SCHEMA_VERSION:
        raise ValueError(f"unsupported plan schema: {d.get('schema')!r}")
    try:
        cps = [_checkpoint_from_dict(cp) for cp in d.get("checkpoints", [])]
        pm = _manifest_from_dict(d["permission_manifest"])
        blocked = _blocked_manifest_paths(pm)
        if blocked:
            # P-098: a drafted or edited plan never asks for a blocklisted path.
            raise ValueError(f"plan asks for a blocked path: {blocked[0]}")
        return Plan(
            schema=int(d["schema"]),
            agent_id=str(d["agent_id"]),
            goals=list(d.get("goals", [])),
            checkpoints=cps,
            permission_manifest=pm,
            estimated_duration_minutes=int(d.get("estimated_duration_minutes", 0)),
            assumptions=list(d.get("assumptions", [])),
        )
    except (TypeError, KeyError) as e:
        # B-19: missing required key / wrong shape → a clean ValueError that every
        # caller's `except (KeyError, ValueError, TypeError)` already handles, instead
        # of a raw TypeError escaping load_plan → a 500.
        raise ValueError(f"malformed plan: {e}") from e


def compute_plan_hash(plan: Plan) -> str:
    """SHA-256 of canonical JSON serialization. Stored in manifest at
    approval time; daemon (Step 9) verifies on every tick. Mismatch
    means someone manually edited plan.json after approval."""
    canonical = json.dumps(plan.to_dict(), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# ── Atomic file I/O (tmp+rename pattern from Phase 2) ─────────────────────────
def _atomic_write_json(path: Path, data: Any) -> None:
    """Write JSON atomically: write to .tmp (0600), fsync, rename. (B-10: 0600
    file + 0700 dir so agent state — plan/grants/state/manifest/global-grants —
    isn't world-readable, matching the audit-log (PR-2E) + codec_jsonstore
    (PR-4C) posture.)"""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    # os.open with 0o600 bypasses umask so the file is never briefly world-readable.
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, sort_keys=False)
        f.flush()
        os.fsync(f.fileno())
    try:
        os.chmod(tmp_path, 0o600)  # defensive: a stale tmp may predate this change
    except OSError:
        pass
    os.replace(tmp_path, path)


def _read_json(path: Path) -> Optional[Dict[str, Any]]:
    if not path.exists():
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        log.warning("read_json failed for %s: %s", path, e)
        return None


def _agent_dir(agent_id: str) -> Path:
    # re-audit: reject path-traversal. The path-param endpoints pass agent_id
    # raw; create_agent slugs are always [\w-]. A '/', '\\', '..', or a leading
    # '.'/'~' could escape _AGENTS_DIR (read/shape JSON outside it). Readers
    # below catch this and degrade to empty so the endpoints return 404, not 500.
    if (not agent_id or "/" in agent_id or "\\" in agent_id or ".." in agent_id
            or agent_id.startswith(".") or agent_id.startswith("~")
            or (codec_portable.WINDOWS and codec_winpaths.problem(agent_id))):  # "d:x" is a folder on another drive
        raise ValueError(f"unsafe agent_id: {agent_id!r}")
    return _AGENTS_DIR / agent_id


# ── Plan R/W ──────────────────────────────────────────────────────────────────
def save_plan(plan: Plan) -> None:
    _atomic_write_json(_agent_dir(plan.agent_id) / "plan.json", plan.to_dict())


def load_plan(agent_id: str) -> Optional[Plan]:
    try:
        d = _read_json(_agent_dir(agent_id) / "plan.json")
    except ValueError:
        return None  # unsafe agent_id → treat as not found
    return plan_from_dict(d) if d else None


# ── State R/W ─────────────────────────────────────────────────────────────────
def save_state(agent_id: str, state: Dict[str, Any]) -> None:
    _atomic_write_json(_agent_dir(agent_id) / "state.json", state)


def load_state(agent_id: str) -> Dict[str, Any]:
    try:
        return _read_json(_agent_dir(agent_id) / "state.json") or {}
    except ValueError:
        return {}


# ── Manifest R/W ──────────────────────────────────────────────────────────────
def save_manifest(agent_id: str, manifest: Dict[str, Any]) -> None:
    _atomic_write_json(_agent_dir(agent_id) / "manifest.json", manifest)


def load_manifest(agent_id: str) -> Dict[str, Any]:
    try:
        return _read_json(_agent_dir(agent_id) / "manifest.json") or {}
    except ValueError:
        return {}


# ── Grants R/W ────────────────────────────────────────────────────────────────
def save_grants(agent_id: str, grants: Dict[str, Any]) -> None:
    _atomic_write_json(_agent_dir(agent_id) / "grants.json", grants)


def load_grants(agent_id: str) -> Dict[str, Any]:
    try:
        return _read_json(_agent_dir(agent_id) / "grants.json") or {}
    except ValueError:
        return {}


def compute_grants_hash(agent_id: str) -> str:
    """SHA-256 of the canonical grants.json (B-4). grants.json is the file that
    actually gates execution; this is stored in the manifest at approval and
    re-synced on every legitimate /grant, so the daemon can detect a
    post-approval out-of-band edit at run start. Mirrors compute_plan_hash."""
    canonical = json.dumps(load_grants(agent_id), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def set_grants_hash(agent_id: str) -> str:
    """Recompute + store manifest.grants_hash after a legitimate grants write
    (approval, /grant). The single sync point so legit changes don't trip the
    run-start tamper check."""
    h = compute_grants_hash(agent_id)
    manifest = load_manifest(agent_id) or {}
    manifest["grants_hash"] = h
    save_manifest(agent_id, manifest)
    return h


def grants_lock(agent_id: str):
    """C5 (Fix #5): cross-process flock around the per-agent grants.json
    read-modify-write (mirrors _status_lock for the manifest CAS). The /grant
    endpoint holds this across load_grants -> modify -> save_grants ->
    set_grants_hash so two concurrent grants can't clobber each other. Falls
    back to a no-op context if codec_jsonstore is unavailable (headless/CI) —
    never breaks grant_permission."""
    try:
        import codec_jsonstore
        return codec_jsonstore.file_lock(_agent_dir(agent_id) / "grants.json")
    except Exception:
        import contextlib
        return contextlib.nullcontext()


# ── Skill-registry validation ─────────────────────────────────────────────────
def validate_plan_skills(plan: Plan, registry=None) -> Tuple[bool, List[str]]:
    """Walk every checkpoint's skills_needed; return (ok, missing_skills).
    If `registry` is None, lazy-imports codec_skill_registry's default
    instance (via codec_dispatch)."""
    if registry is None:
        try:
            from codec_dispatch import registry as _reg
            registry = _reg
        except Exception:
            log.warning("codec_dispatch unavailable; cannot validate skills")
            return (False, ["__registry_unavailable__"])

    known = set(registry.names() or [])
    needed = set()
    for cp in plan.checkpoints:
        needed.update(cp.skills_needed)
    needed.update(plan.permission_manifest.skills)

    missing = sorted(needed - known)
    return (len(missing) == 0, missing)


# ── Qwen-3.6 client ───────────────────────────────────────────────────────────
# Hotfix: read URL+model from ~/.codec/config.json:llm_base_url+llm_model.
# Falls back to codec_config defaults. Hardcoded values were wrong (8090 is
# the dashboard port; the LLM lives at 8083).
def _qwen_url() -> str:
    try:
        from codec_config import QWEN_BASE_URL
        return f"{QWEN_BASE_URL.rstrip('/')}/chat/completions"
    except Exception:
        return "http://localhost:8083/v1/chat/completions"


def _qwen_model() -> str:
    """The model id the planner sends: codec_models' "plan" role (config llm_model),
    read per call so a model switch is followed without a restart (P-057, E-14;
    docs/RUNNER-PLANNER-MODEL-ROLE-DESIGN.md). _local_llm still keeps it local."""
    import codec_models
    try:
        return codec_models.resolve("plan")
    except Exception:
        return codec_models.default_for("plan")


def _qwen_base() -> str:
    """Base URL (no /chat/completions) for codec_llm.call — call-time resolved."""
    try:
        from codec_config import QWEN_BASE_URL
        return QWEN_BASE_URL
    except Exception:
        return "http://localhost:8083/v1"


def _local_llm() -> tuple:
    """(base_url, model) for this call: always the local model, even while the
    owner has switched chat to a cloud model (Step 8 Q1: no cloud fallback for
    Project-mode agents). See codec_cloud_models.local_only."""
    base, model = _qwen_base(), _qwen_model()
    try:
        import codec_cloud_models
        return codec_cloud_models.local_only(base, model)
    except Exception:
        return base, model


QWEN_URL = _qwen_url()       # back-compat — module-level constant for tests
QWEN_MODEL = _qwen_model()   # back-compat
QWEN_TIMEOUT = 60  # seconds


class QwenUnavailableError(RuntimeError):
    """Qwen-3.6 service down or unreachable."""


class PlanValidationError(ValueError):
    """Plan failed schema or skill-registry validation."""


def _qwen_chat(user_prompt: str, system_prompt: str = "",
               max_tokens: int = 4000) -> str:
    """Call local Qwen-3.6 OpenAI-compatible endpoint. Returns the
    assistant's content string. Raises QwenUnavailableError on
    network failure or non-2xx response.

    URL + model resolved at call time via _qwen_base() / _qwen_model()
    so they pick up ~/.codec/config.json:llm_base_url + :llm_model
    rather than the deploy-time hardcoded values."""
    # A-12 (PR-3E-2c): canonical codec_llm.call(raise_on_error=True) replaces the
    # inline POST + per-failure raises. The adapter maps codec_llm.LLMError onto
    # the public QwenUnavailableError, so callers' `except QwenUnavailableError`
    # is unchanged. (Now also strips <think> + enable_thinking=False — the
    # downstream JSON parse is more robust for it.)
    import codec_llm
    _base, _model = _local_llm()
    try:
        return codec_llm.call(
            [
                {"role": "system", "content": system_prompt or ""},
                {"role": "user",   "content": user_prompt},
            ],
            base_url=_base, model=_model,
            max_tokens=max_tokens, temperature=0.2,
            timeout=QWEN_TIMEOUT, raise_on_error=True,
        )
    except codec_llm.LLMError as e:
        raise QwenUnavailableError(f"qwen3.6 unavailable: {e}") from e


# ── Plan drafting ─────────────────────────────────────────────────────────────
_PLAN_SYSTEM_PROMPT = """You are CODEC's plan generator. The user describes a project. \
You return ONLY a JSON object matching this schema:

{
  "goals":         [<string>, ...],
  "checkpoints": [
    {
      "title":           <string>,
      "description":     <string>,
      "skills_needed":   [<skill_name>, ...],
      "expected_output": <string>,
      "step_budget":     <int, default 60 — use 40 for simple single-skill checkpoints, 60 for multi-fetch or multi-file work, 80+ for checkpoints with many retries expected>
    }
  ],
  "permission_manifest": {
    "read_paths":      [<glob — use ~/path/to/dir/** or ~/path/to/dir/*.ext, NOT ~/path/**/*.ext because ** alone already covers all depths>, ...],
    "write_paths":     [<glob — MUST be under the project folder named in the request unless user grants more>, ...],
    "network_domains": [<domain>, ...],
    "skills":          [<union of all checkpoints.skills_needed>, ...],
    "destructive_ops": [<op-id>, ...]
  },
  "estimated_duration_minutes": <int>,
  "assumptions": [<string>, ...]
}

Rules:
- Output ONLY valid JSON. No prose before or after.
- skills_needed MUST be skill names from the user-supplied registry list. Never invent skill names.
  Common confusions to avoid:
  • NO `file_read` skill → use `file_ops` (reads, writes, appends, lists directories)
  • NO `fetch_url` → use `web_fetch`
  • NO `read_file` → use `file_ops`
  • `file_search` is for finding a file BY NAME across the whole Mac (uses macOS Spotlight). It opens a Terminal window and returns at most 5 results. Do NOT use it to list all files in a directory — use `file_ops` for that (e.g. "list all .md files in ~/codec-repo/docs/").
  • For reading or writing files in a known directory: use `file_ops`, not `file_search`.
- step_budget MUST be at least 60 per checkpoint. The runtime will floor to 60 anyway, so values below 60 are useless. Use 60 for simple single-skill work, 80 for multi-step, 100+ for complex tasks.
- write_paths default to the project folder named in the request (folder/**). Never list a path under ~/.codec, ~/.ssh or another system folder: such a plan is refused.
- network_domains MUST list every site the plan will open or fetch (bare host, e.g. example.com). The agent can reach only these; any other site stops the run until the user allows it.
- destructive_ops list any irreversible operations (deletes, payments, sending emails on user's behalf). They will require additional consent at runtime.
- estimated_duration_minutes is your best honest guess.
"""


def _plan_system_prompt() -> str:
    """_PLAN_SYSTEM_PROMPT, with what it says about paths and file_search true for Windows there."""
    if not codec_portable.WINDOWS:
        return _PLAN_SYSTEM_PROMPT
    return _PLAN_SYSTEM_PROMPT.replace(
        "across the whole Mac (uses macOS Spotlight). It opens a Terminal window and returns at most 5 results.",
        "in the user's Documents, Desktop, Downloads and Projects folders. It returns only the first matches.",
    ).replace(
        "or another system folder: such a plan is refused.\n",
        "or another system folder: such a plan is refused.\n"
        "- This computer runs Windows. Write every path with forward slashes, starting with ~/ or a drive letter: "
        "~/Documents/x or C:/Users/name/x. A path that starts with a slash, a network path and anything under "
        "~/AppData, C:/Windows, C:/Program Files or C:/ProgramData is refused too.\n"
        "- Files can be written only in Documents, Desktop, Downloads, Projects, ~/codec-workspace and the project "
        "folder, and never as scripts or programs (.js, .bat, .ps1 and the like): put JavaScript inside the HTML file.\n",
    )


def draft_plan(agent_id: str, description: str, registry=None,
               available_skills: Optional[List[str]] = None,
               project_dir: Optional[Path] = None) -> Plan:
    """Call Qwen-3.6 with the project description, parse response into Plan,
    validate against skill registry. Raises PlanValidationError on schema or
    validation failure; QwenUnavailableError on LLM unavailability.

    Phase 3.5: when `project_dir` is provided, the LLM is told to default
    write_paths to that folder so files the agent creates land somewhere
    the user can open in an IDE."""
    if registry is None:
        try:
            from codec_dispatch import registry as _reg
            registry = _reg
        except Exception:
            raise PlanValidationError("codec_dispatch unavailable; cannot validate skills")

    if available_skills is None:
        available_skills = sorted(registry.names() or [])

    project_hint = ""
    if project_dir is not None:
        project_hint = (
            f"\nProject folder: {Path(project_dir).as_posix()}\n"
            f"Default write_paths for this agent: \"{Path(project_dir).as_posix()}/**\". "
            f"Files the user will open in their IDE land here. "
            f"Don't write outside this folder unless the project description "
            f"explicitly requires it.\n"
        )

    user_prompt = (
        f"agent_id: {agent_id}\n\n"
        f"Available skills (registry): {', '.join(available_skills)}\n"
        f"{project_hint}\n"
        f"Project description:\n{description}\n\n"
        f"Generate the JSON plan now."
    )

    try:
        raw = _qwen_chat(user_prompt, _plan_system_prompt())
    except QwenUnavailableError:
        raise
    except (ConnectionError, OSError, RuntimeError) as e:
        raise QwenUnavailableError(f"qwen3.6 error: {e}")

    # Strip code fences if Qwen wraps in ```json ... ```
    raw = raw.strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*", "", raw)
        raw = re.sub(r"\s*```\s*$", "", raw)

    try:
        d = json.loads(raw)
    except json.JSONDecodeError as e:
        raise PlanValidationError(f"qwen3.6 returned non-JSON: {e}; raw={raw[:300]!r}")

    # Detect "too_vague" sentinel from LLM
    if d.get("too_vague"):
        raise PlanValidationError("too_vague: description needs clarification")

    # Inject schema + agent_id (LLM doesn't need to know schema number)
    d.setdefault("schema", PLAN_SCHEMA_VERSION)
    d.setdefault("agent_id", agent_id)

    # Compute checkpoint IDs deterministically
    for cp in d.get("checkpoints", []):
        cp.setdefault("id", _stable_checkpoint_id(cp))

    try:
        plan = plan_from_dict(d)
    except (KeyError, ValueError, TypeError) as e:
        raise PlanValidationError(f"plan schema invalid: {e}")

    ok, missing = validate_plan_skills(plan, registry=registry)
    if ok:
        return plan

    # PR #41: plan-time hallucination retry. Mirror of the execution-time
    # retry shipped in PR #35 (codec_agent_runner._build_correction_nudge).
    # Real-world Qwen drift hits both layers — at execution it picks
    # `fetch_url` instead of `web_fetch`; at planning it picks `file_read`
    # instead of `file_ops`. Same cure: re-prompt ONCE with an explicit
    # closed-world correction, fail hard if the second draft still misses.
    log.info("[%s] plan referenced unknown skills %s; retrying with correction nudge",
             agent_id, missing)
    correction = (
        f"\n\nYour previous draft referenced these skills which DO NOT EXIST "
        f"in the registry: {sorted(missing)}.\n"
        f"You MUST pick from this exact list — do not invent names, do not "
        f"add suffixes (no _v2, no _read, no _write versions of unrelated "
        f"skills). The full allowed set is:\n"
        f"  {', '.join(available_skills)}\n\n"
        f"Common confusions:\n"
        f"  - Need to read a file? Use `file_ops` (it reads, writes, "
        f"appends, lists). There is NO `file_read` skill.\n"
        f"  - Need to fetch a URL? Use `web_fetch`. There is NO `fetch_url`.\n"
        f"  - Need to search files? Use `file_search`.\n\n"
        f"Re-emit the entire JSON plan with valid skill names only."
    )
    retry_prompt = user_prompt + correction
    try:
        raw2 = _qwen_chat(retry_prompt, _plan_system_prompt())
    except (QwenUnavailableError, ConnectionError, OSError, RuntimeError) as e:
        # If the retry call itself fails, surface the ORIGINAL validation
        # error — that's more diagnostic than "qwen flaked on retry".
        raise PlanValidationError(
            f"plan references unknown skills: {missing} "
            f"(retry failed: {e})"
        )
    raw2 = raw2.strip()
    if raw2.startswith("```"):
        raw2 = re.sub(r"^```(?:json)?\s*", "", raw2)
        raw2 = re.sub(r"\s*```\s*$", "", raw2)
    try:
        d2 = json.loads(raw2)
    except json.JSONDecodeError as e:
        raise PlanValidationError(
            f"plan references unknown skills: {missing} "
            f"(retry returned non-JSON: {e})"
        )
    if d2.get("too_vague"):
        raise PlanValidationError("too_vague: description needs clarification")
    d2.setdefault("schema", PLAN_SCHEMA_VERSION)
    d2.setdefault("agent_id", agent_id)
    for cp in d2.get("checkpoints", []):
        cp.setdefault("id", _stable_checkpoint_id(cp))
    try:
        plan2 = plan_from_dict(d2)
    except (KeyError, ValueError, TypeError) as e:
        raise PlanValidationError(f"retry plan schema invalid: {e}")
    ok2, missing2 = validate_plan_skills(plan2, registry=registry)
    if not ok2:
        # Second miss — give up. Surface BOTH attempts so the user can see
        # the model is consistently confused (e.g. truly unfixable phrasing).
        raise PlanValidationError(
            f"plan references unknown skills after retry: "
            f"first={sorted(missing)}, second={sorted(missing2)}"
        )
    log.info("[%s] retry succeeded; using corrected plan", agent_id)
    return plan2


def _stable_checkpoint_id(cp_dict: Dict[str, Any]) -> str:
    """SHA-1 first 8 of (title + description). Stable across re-drafts of
    the same conceptual checkpoint."""
    seed = f"{cp_dict.get('title', '')}|{cp_dict.get('description', '')}"
    return hashlib.sha1(seed.encode("utf-8")).hexdigest()[:8]


class DescriptionTooVagueError(ValueError):
    """User's project description couldn't be scoped after MAX_CLARIFYING_ROUNDS."""


def _ask_user(question: str, *, agent_id: str,
              deadline_seconds: int = 600) -> Tuple[str, Any]:
    """Lazy-loaded codec_ask_user.ask wrapper. Returns (status, answer).
    status ∈ {"answered", "timeout"}.

    Bugfix: this previously called ask(question, source=..., deadline_seconds=...)
    and expected a (status, answer) tuple back — but the real ask() signature has
    no `source`/`deadline_seconds` kwargs (it's `timeout`/`asked_from`) and returns
    a plain answer STRING (with TIMEOUT_SENTINEL/DISABLED_SENTINEL on failure), not
    a tuple. The clarifying-question loop would TypeError the instant it fired —
    this feature has never actually worked. Fixed to call the real API and map its
    sentinel-string return back into the (status, answer) shape callers expect."""
    try:
        from codec_ask_user import ask, TIMEOUT_SENTINEL, DISABLED_SENTINEL
    except Exception as e:
        log.warning("codec_ask_user unavailable: %s", e)
        return ("timeout", None)
    answer = ask(question, timeout=deadline_seconds,
                 asked_from="agent_plan", agent=f"agent_plan:{agent_id}")
    if answer in (TIMEOUT_SENTINEL, DISABLED_SENTINEL):
        return ("timeout", None)
    return ("answered", answer)


def draft_plan_with_clarification(agent_id: str, description: str,
                                  registry=None,
                                  max_rounds: int = MAX_CLARIFYING_ROUNDS,
                                  project_dir: Optional[Path] = None) -> Plan:
    """Wrap draft_plan with a clarifying-question loop. If LLM returns
    {"too_vague": True, "clarifying_questions": [...]}, ask user via
    codec_ask_user.ask, append answers to description, retry. After
    max_rounds without convergence, raise DescriptionTooVagueError.

    Phase 3.5: `project_dir` (when provided) is forwarded to draft_plan
    so the LLM defaults write_paths to the human-browseable folder."""
    enriched_description = description

    for round_idx in range(max_rounds + 1):
        try:
            return draft_plan(agent_id, enriched_description, registry=registry,
                              project_dir=project_dir)
        except PlanValidationError as e:
            # Check if this was a "too_vague" response (sentinel from LLM)
            if "too_vague" in str(e).lower():
                if round_idx >= max_rounds:
                    raise DescriptionTooVagueError(
                        f"description still too vague after {max_rounds} rounds"
                    )
                # Re-call qwen JUST to extract clarifying questions
                raw = _qwen_chat(
                    user_prompt=enriched_description,
                    system_prompt="The previous attempt was too vague. Output ONLY a JSON object: "
                                  "{\"clarifying_questions\": [<q1>, <q2>, <q3>]}",
                )
                try:
                    qs = json.loads(raw).get("clarifying_questions", [])
                except json.JSONDecodeError:
                    qs = ["Can you describe what you want CODEC to build, in more concrete terms?"]
                # Ask user; combine answer with description and retry
                full_q = "I need clarification before drafting a plan:\n\n" + \
                         "\n".join(f"  {i+1}. {q}" for i, q in enumerate(qs[:3]))
                status, ans = _ask_user(full_q, agent_id=agent_id)
                if status != "answered":
                    raise DescriptionTooVagueError(
                        f"clarification not answered (status={status})"
                    )
                enriched_description = (
                    f"{enriched_description}\n\n[user clarification round {round_idx+1}]\n{ans}"
                )
            else:
                raise  # bubble other validation errors

    raise DescriptionTooVagueError(f"reached max_rounds={max_rounds} unexpectedly")


# ── Global allowlist (Q4 — cross-agent permissions) ───────────────────────────
_GLOBAL_GRANT_KINDS = frozenset({
    "network_domains", "read_paths", "write_paths", "skills",
})


def _empty_global_grants() -> Dict[str, Any]:
    return {
        "schema": GLOBAL_GRANTS_SCHEMA_VERSION, "version": 0,
        "network_domains": [], "read_paths": [], "write_paths": [], "skills": [],
    }


def load_global_grants() -> Dict[str, Any]:
    """Read ~/.codec/agent_global_grants.json, returning empty struct if missing."""
    return _read_json(_GLOBAL_GRANTS_PATH) or _empty_global_grants()


def add_global_grant(kind: str, value: str) -> None:
    """Add `value` to the global allowlist for `kind`. Idempotent.
    Bumps version and writes atomically."""
    if kind not in _GLOBAL_GRANT_KINDS:
        raise ValueError(f"invalid grant kind: {kind!r}; expected one of {sorted(_GLOBAL_GRANT_KINDS)}")
    g = load_global_grants()
    if value not in g[kind]:
        g[kind] = sorted(g[kind] + [value])
    g["version"] = int(g.get("version", 0)) + 1
    g["updated_at"] = _now_iso()
    _atomic_write_json(_GLOBAL_GRANTS_PATH, g)


def remove_global_grant(kind: str, value: str) -> None:
    """Remove `value` from `kind`. Idempotent (no-op if absent)."""
    if kind not in _GLOBAL_GRANT_KINDS:
        raise ValueError(f"invalid grant kind: {kind!r}")
    g = load_global_grants()
    if value in g[kind]:
        g[kind] = [v for v in g[kind] if v != value]
    g["version"] = int(g.get("version", 0)) + 1
    g["updated_at"] = _now_iso()
    _atomic_write_json(_GLOBAL_GRANTS_PATH, g)


def _now_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ── Status transitions ────────────────────────────────────────────────────────
class InvalidStatusTransition(ValueError):
    """Disallowed status transition attempted."""


# Step 8 manages: draft_pending → awaiting_approval → approved/rejected/revised.
# Step 9 adds: approved → running → checkpoint_completed/blocked_*/aborted/completed.
_VALID_TRANSITIONS: Dict[str, frozenset] = {
    # B-9: pre-approval states gain `aborted` so an agent stuck mid-draft or
    # sitting in the approval queue can be cleanly terminated (the recovery
    # affordance B-8/PR-7G gave running/blocked agents, extended to the
    # never-ran states). `rejected` is a decision about the PLAN; `aborted` is
    # killing the AGENT — distinct affordances, both reachable pre-run.
    "draft_pending":         frozenset({"awaiting_approval", "plan_failed", "aborted"}),
    "awaiting_approval":     frozenset({"approved", "rejected", "revised", "aborted"}),
    "revised":               frozenset({"awaiting_approval", "aborted"}),
    # `approved → aborted` (review fix C1): a plan-hash mismatch or
    # missing-hash check at run-start fires while the agent is still in
    # `approved` status (before transitioning to `running`). We must allow
    # that abort path; otherwise the tamper-detection code raises
    # InvalidStatusTransition and the bare-except handler papers over it.
    # Plan deviation from PHASE3-STEP9-PLAN.md Task 2 — intentional,
    # security-critical addition.
    "approved":              frozenset({"rejected", "running", "aborted"}),
    "rejected":              frozenset(),
    "plan_failed":           frozenset({"draft_pending"}),  # retry path

    # Step 9 runtime states
    "running":               frozenset({"completed", "aborted", "paused",
                                        "blocked_on_permission",
                                        "blocked_on_destructive",
                                        "blocked_on_qwen",
                                        "crashed_resumed"}),
    "paused":                frozenset({"running", "aborted"}),
    "blocked_on_permission": frozenset({"running", "aborted"}),
    "blocked_on_destructive": frozenset({"running", "aborted"}),
    # Phase 3.5 review fix C2: dedicated status for Qwen-3.6 unavailability.
    # Distinct from blocked_on_permission (no permission to grant — service
    # is just down). Daemon auto-resumes on next tick when Qwen comes back.
    "blocked_on_qwen":       frozenset({"running", "aborted"}),
    "crashed_resumed":       frozenset({"running", "aborted"}),
    "completed":             frozenset(),
    "aborted":               frozenset(),
}


def _status_lock(manifest_path: Path):
    """B-7: cross-process flock for the status CAS (same primitive PR-4E uses
    for audit.log). Falls back to a no-op context if codec_jsonstore is
    unavailable (headless/CI) — never breaks set_status."""
    try:
        import codec_jsonstore
        return codec_jsonstore.file_lock(manifest_path)
    except Exception:
        import contextlib
        return contextlib.nullcontext()


def set_status(agent_id: str, new_status: str, reason: Optional[str] = None,
               extra: Optional[Dict[str, Any]] = None,
               refuse_from: Iterable[str] = ()) -> None:
    """Atomically + cross-process-safely transition manifest.json's status (B-7).

    The load → validate-transition → write CAS runs under a flock on the
    manifest, so a daemon write and a concurrent PWA write can't clobber each
    other or skip a transition (the daemon's _atomic_set_status wraps this, so
    both processes share the one lock). Raises InvalidStatusTransition if the
    move violates the state machine.

    `extra` (B-9): a dict of fields merged into the manifest INSIDE the same
    flock block as the status transition, before the single save_manifest. This
    is the atomicity guarantee that lets approve_plan stamp status=approved and
    its plan_hash/grants_hash in one write — there is no crash window where
    status=approved coexists with a missing hash (which would brick run-start
    tamper detection).

    `refuse_from`: current statuses this caller may not move away from, even
    where the state machine allows it, checked inside the same flock. The
    runner's run-start passes ("paused",) so an owner's Pause that lands just
    before a thread starts is kept (paused -> running stays the /resume
    route's move; docs/AGENT-RUNNER-PAUSE-RACE-DESIGN.md)."""
    agent_dir = _agent_dir(agent_id)
    agent_dir.mkdir(parents=True, exist_ok=True)  # so the .lock sidecar can be created
    manifest_path = agent_dir / "manifest.json"
    with _status_lock(manifest_path):
        manifest = load_manifest(agent_id)
        current = manifest.get("status", "draft_pending")
        allowed = _VALID_TRANSITIONS.get(current, frozenset())
        if current in refuse_from:
            raise InvalidStatusTransition(
                f"cannot transition {current!r} → {new_status!r} here "
                f"(this caller never moves an agent out of {current!r})"
            )
        if new_status not in allowed:
            raise InvalidStatusTransition(
                f"cannot transition {current!r} → {new_status!r} "
                f"(allowed: {sorted(allowed)})"
            )
        manifest["status"] = new_status
        manifest["updated_at"] = _now_iso()
        if reason:
            manifest["status_reason"] = reason
        if extra:
            manifest.update(extra)
        save_manifest(agent_id, manifest)


# ── Audit helper ──────────────────────────────────────────────────────────────
def _audit(event: str, source: str, message: str = "",
           correlation_id: str = "", outcome: str = "ok",
           level: str = "info", extra: Optional[Dict[str, Any]] = None) -> None:
    """Lazy-imported codec_audit emit. Centralized so tests can monkeypatch."""
    try:
        from codec_audit import audit
    except Exception as e:
        log.debug("codec_audit unavailable for %s: %s", event, e)
        return
    audit(event=event, source=source, message=message,
          correlation_id=correlation_id, outcome=outcome,
          level=level, extra=dict(extra or {}))


# ── Project folder (Phase 3.5: Claude Code-style human-browseable dir) ────────
_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _slugify(title: str) -> str:
    """Convert a title to a filesystem-safe slug.
    "Build a Telegram bot for Marbella property!" → "build-a-telegram-bot-for-marbella-property".
    Falls back to "project" if the title has no alphanumeric characters."""
    s = _SLUG_RE.sub("-", (title or "").lower()).strip("-")
    if not s:
        s = "project"
    s = s[:MAX_PROJECT_SLUG_LEN].rstrip("-") or "project"
    # "con", "nul" and "com1" are devices on Windows, not folder names
    return f"project-{s}" if codec_portable.WINDOWS and codec_winpaths.problem(s) else s


def _project_root() -> Path:
    """Return the configured project root, with config.json override.
    Resolved at call time so tests can monkeypatch _PROJECT_ROOT or set
    CODEC_PROJECT_ROOT_DIR via monkeypatch.setenv."""
    # config.json override (~/.codec/config.json:agents.project_root_dir)
    cfg = Path(config_path())
    if cfg.exists():
        try:
            data = json.loads(cfg.read_text())
            override = (data.get("agents") or {}).get("project_root_dir")
            if override:
                return Path(codec_winpaths.expand(override))
        except Exception:
            pass
    return _PROJECT_ROOT


def create_project_folder(title: str, agent_id: str) -> Path:
    """Create a human-browseable project folder for this agent.
    Returns absolute Path. Disambiguates if the slug already exists."""
    root = _project_root()
    root.mkdir(parents=True, exist_ok=True)
    base_slug = _slugify(title)
    candidate = root / base_slug
    suffix = 2
    while candidate.exists():
        candidate = root / f"{base_slug}-{suffix}"
        suffix += 1
        if suffix > 99:
            # Pathological case: 99 collisions → fall back to agent_id suffix
            candidate = root / f"{base_slug}-{agent_id}"
            break
    candidate.mkdir(parents=True, exist_ok=False)
    return candidate.resolve()


# ── Public orchestrator ───────────────────────────────────────────────────────
def _new_agent_id() -> str:
    return f"agent_{secrets.token_hex(6)}"


# ── User-typed path extraction (auto-grant) ───────────────────────────────────
#
# When the user explicitly types a path like ~/conscripted-2026/ in their project
# description, they're effectively authorizing the agent to read/write there.
# We extract those paths post-draft and inject them into the manifest so the
# plan approval flow grants them in one click instead of blocking mid-run.

import re as _re_path

# Match ~/foo/bar, $HOME/foo/bar, /Users/<name>/foo/bar
_PATH_TOKEN = _re_path.compile(
    r"(?P<path>"
      r"(?:~|\$HOME|/Users/[A-Za-z0-9_.-]+)"
      r"/[A-Za-z0-9_.\-/]+"
    r")"
)
# On Windows: ~ or a drive, then either slash. Inside quotes a name may hold spaces.
# Outside them a name that goes on where it is cut is left out, it would be another
# folder: D:\work\!old is not D:\work, and neither is D:\work - old\x.
_WINDOWS_PATH_TOKEN = _re_path.compile(
    r"(?P<q>[\"'`])?(?<![\w~:/\\.-])"
    r"(?P<path>(?:~|[A-Za-z]:)[\\/]"
      r"(?(q)(?:(?!(?P=q))[^\"<>|?*:\r\n])+(?=(?P=q)(?!\w)|[*?])"
      r"|[\w.\\/~-]+(?=[*?]|[\"'`)\]}>.,;:!\u2026\u201d\u2019\u00bb]*(?:\s|\Z))"
      r"(?![^\s\\/]*[^\S\r\n][^\\/\r\n:~]*[^\s\\/:~]\\))"
    r")"
)

# Never auto-grant these — keep approval friction.
#
# Closes audit findings D-14 (missing skill/plugin/auth/oauth paths) and
# D-16 (anchorless substring match). Each entry is `/`-separated and matched
# as a sequence of consecutive path SEGMENTS — not raw substring. So
# `~/Documents/notes_ssh/` does NOT match `/.ssh` (the segment is
# `notes_ssh`, not `.ssh`), but `~/.ssh/config` does (segment `.ssh`).
_PATH_BLOCKLIST_SUBSTRINGS = (
    # Pre-D-14 entries:
    "/.ssh", "/.aws", "/.gnupg", "/.config/gh", "/Library/Keychains",
    "/Library/Application Support/com.apple",
    "/.codec/secrets", "/.codec/auth",
    "/etc/", "/var/", "/private/", "/System/", "/usr/local/etc",
    # D-14 closure: every security-sensitive ~/.codec/* path. Auto-grant
    # to any of these chains to D-1 RCE (skill drop → restart → exec).
    "/.codec/skills",
    "/.codec/plugins",
    "/.codec/oauth_state.json",
    "/.codec/audit.log",
    "/.codec/agents",
    "/.codec/agent_global_grants.json",
    "/.codec/config.json",
    "/.codec/memory.db",
    # Owner, 12 Nov 2026: the owner's own notes (docs/NOTES-DESIGN.md) are
    # never read or written by an agent.
    "/.codec/notes",
)


# R-02 (owner, 12 Nov 2026): system folders, matched only at the filesystem root,
# so a project in ~/work/var/site is not /var. Every other entry still matches
# as a segment sequence anywhere in the path (D-16).
_PATH_BLOCKLIST_ROOT_ANCHORED = frozenset({
    "/etc/", "/var/", "/private/", "/System/", "/usr/local/etc",
})

_GLOB_CHARS = "*?["


def _blocklist() -> tuple:
    """_PATH_BLOCKLIST_SUBSTRINGS. On Windows without the folders at the Mac's
    root (a path without a drive is refused there anyway, and D:/private is the
    owner's own), and with AppData and the whole of ~/.codec: the keys that a
    Mac has in the Keychain are a file in it there."""
    if not codec_portable.WINDOWS:
        return _PATH_BLOCKLIST_SUBSTRINGS
    return tuple(b for b in _PATH_BLOCKLIST_SUBSTRINGS
                 if b not in _PATH_BLOCKLIST_ROOT_ANCHORED) + ("/.codec", "/AppData")


def _folded_parts(path: str) -> List[str]:
    """The path's segments, case-folded (the Mac's disk is case-insensitive, so
    ~/.SSH is ~/.ssh), after expanduser and abspath (which collapses `..` and
    `.`; a relative path is read against the process's folder, as the runner's
    realpath reads a relative grant). Raises on an unusable path."""
    if codec_portable.WINDOWS:
        # Without the drive, so the list holds on every one. upper() first: a
        # dotless i or a long s becomes the plain letter it can pass for.
        rest = ntpath.splitdrive(ntpath.abspath(codec_winpaths.expand(path)))[1]
        return [s.upper().casefold() for s in rest.split("\\") if s]
    absolute = os.path.abspath(os.path.expanduser(path))
    return [s.casefold() for s in absolute.split(os.sep) if s]


def _pattern_parts(blocked_pattern: str) -> List[str]:
    return [s.casefold() for s in blocked_pattern.split("/") if s]


def _path_segments_match(path: str, blocked_pattern: str) -> bool:
    """Segment-aware match (D-16 closure). Returns True iff
    `blocked_pattern`'s `/`-separated segments appear consecutively in
    `path`'s segments, compared case-folded (R-02). `path` is expanduser'd +
    made absolute (collapses `..` and `.`) before comparison. An entry in
    `_PATH_BLOCKLIST_ROOT_ANCHORED` matches only at the filesystem root (R-02).

    Examples:
        _path_segments_match("~/.ssh/config", "/.ssh") → True
        _path_segments_match("~/.SSH/config", "/.ssh") → True
        _path_segments_match("~/Documents/notes_ssh/", "/.ssh") → False
        _path_segments_match("~/.codec/skills/x.py", "/.codec/skills") → True
        _path_segments_match("/etc/passwd", "/etc/") → True
        _path_segments_match("~/work/var/site", "/var/") → False
    """
    blocked_parts = _pattern_parts(blocked_pattern)
    if not blocked_parts:
        return False
    try:
        path_parts = _folded_parts(path)
    except Exception:
        return True  # fail-safe: treat unparseable paths as blocked
    n = len(blocked_parts)
    if blocked_pattern in _PATH_BLOCKLIST_ROOT_ANCHORED:
        return path_parts[:n] == blocked_parts
    for i in range(len(path_parts) - n + 1):
        if path_parts[i:i + n] == blocked_parts:
            return True
    return False


def _blocked_locations() -> List[List[str]]:
    """R-02: the blocked folders as absolute, case-folded segment lists. A root
    anchored entry is itself; every other entry is taken both under the home
    folder (~/.ssh, ~/Library/Keychains) and at the filesystem root
    (/Library/Keychains)."""
    home = _folded_parts("~")
    out = []
    for b in _blocklist():
        parts = _pattern_parts(b)
        out.append(parts)
        if b not in _PATH_BLOCKLIST_ROOT_ANCHORED:
            out.append(home + parts)
    return out


def _grant_contains_blocked(path: str) -> bool:
    """R-02: True iff a grant's root folder is a blocked folder or one of its
    parents (~, ~/**, ~/.codec/**, ~/Library/**, /Users/**, /, /usr/**), so the
    runtime gate (realpath prefix) would let the agent into it. The root is the
    path before its first glob character; a glob inside a segment (~/.co*/**)
    makes the folder above it the root, and a bare glob (`**`, `*.md`) is rooted
    at `/`, as the runner's `_path_allowed` reads it. An empty grant grants
    nothing there and is not refused here."""
    if not path:
        return False
    if codec_portable.WINDOWS:
        path = path.replace("\\", "/")
    try:
        cut = min([i for i in (path.find(c) for c in _GLOB_CHARS) if i >= 0],
                  default=-1)
        root = path if cut < 0 else path[:cut]
        if cut >= 0 and root and not root.endswith("/"):
            root = root[:root.rfind("/") + 1] or "."
        root = root or "/"
        root_parts = _folded_parts(root)
        n = len(root_parts)
        return any(loc[:n] == root_parts for loc in _blocked_locations())
    except Exception:
        return True  # fail-safe: treat unparseable paths as blocked


def windows_path_refused(path: str, glob: bool = False) -> bool:
    """On Windows: is this text refused as a path, wherever it leads? What
    codec_winpaths.problem refuses, `..`, a path that starts with a slash (the
    root of whatever drive the program is on), another account's `~name`, a
    `%NAME%` and a space at either end. Text only, and asked before anything
    looks at the disk: looking up a network path already signs in there."""
    return bool(codec_winpaths.problem(path, glob=glob)
                or path != path.strip() or path[0] in "\\/"
                or re.match(r"~[^\\/]", path) or re.search(r"%\w[\w()]*%", path)
                or ".." in re.split(r"[\\/]", path))


def windows_real(path: str) -> str:
    """Where this path leads on Windows: links, short names and letter case
    resolved. OSError when a link is still in it afterwards. Windows keeps old
    ones (~/Application Data is AppData) whose rights can stop realpath from
    following them, and a comparison would take such a link for a plain folder."""
    real = part = ntpath.realpath(codec_winpaths.expand(path))
    while part != ntpath.dirname(part):
        if codec_portable.is_link(part):
            raise OSError(f"a link that cannot be followed: {part}")
        part = ntpath.dirname(part)
    return real


def _windows_refuses(grant: str) -> bool:
    """What only Windows adds to _is_path_blocklisted. The grant's root folder
    (as in _grant_contains_blocked, and as the runner's gate reads it, which
    takes D:/x/.ssh* for the folder D:/x/.ssh) is taken as typed and as the disk
    resolves it, through junctions, short names and moved folders. Refused: a
    folder on the network, the whole folder of an account, the folders of
    Windows and of other programs (codec_winpaths.blocked_roots), and every
    parent of one."""
    if windows_path_refused(grant, glob=True):
        return True
    root = re.split(r"[*?\[]", grant, maxsplit=1)[0]
    if root != grant:
        root = root[:max(root.rfind("/"), root.rfind("\\")) + 1] or "."
    try:
        accounts = codec_winpaths.fold(ntpath.dirname(ntpath.abspath(codec_winpaths.expand("~"))))
        closed = codec_winpaths.blocked_roots()
        closed += [ntpath.realpath(c) for c in closed]
        for start in {root, grant.partition("*")[0] or root}:
            typed = ntpath.abspath(codec_winpaths.expand(start))
            real = windows_real(typed)
            for folder in (typed, real):
                if folder.startswith("\\\\") or codec_winpaths.fold(ntpath.dirname(folder)) == accounts:
                    return True
                if any(codec_winpaths.under(a.upper(), b.upper())
                       for c in closed for a, b in ((folder, c), (c, folder))):
                    return True
            if any(_path_segments_match(real, b) for b in _blocklist()) or _grant_contains_blocked(real):
                return True
        return False
    except Exception:
        return True  # fail-safe: treat unparseable paths as blocked


def _is_path_blocklisted(path: str) -> bool:
    """True iff the path traverses any segment-sequence in
    `_PATH_BLOCKLIST_SUBSTRINGS` (D-14 + D-16 closure, case-folded and with the
    system folders anchored at `/` since R-02), or, as a grant, contains a
    blocked folder (R-02). Windows adds `_windows_refuses`."""
    if codec_portable.WINDOWS and path and _windows_refuses(path):
        return True
    return (any(_path_segments_match(path, b) for b in _blocklist())
            or _grant_contains_blocked(path))


def _blocked_manifest_paths(pm: "PermissionManifest") -> List[str]:
    """P-098: the read_paths / write_paths entries of a manifest that are on the
    blocklist (same segment match as typed paths)."""
    out = []
    for kind in ("read_paths", "write_paths"):
        for p in getattr(pm, kind, None) or []:
            if _is_path_blocklisted(str(p)):
                out.append(str(p))
    return out


def _normalize_path(p: str) -> str:
    if codec_portable.WINDOWS:
        return re.sub(r"[\\/]+", "/", p.rstrip(" .")).rstrip("/")
    p = p.rstrip(".,;:!?\"')\n")
    if p.endswith("/"):
        p = p[:-1]
    return p


# The text of an attached file (the blocks the chat and Auto pages add): somebody else's words.
_ATTACHED_TEXT = re.compile(r"\[(DOCUMENT: |IMAGE ANALYSIS of )[^\n]*\]\n.*?\n\[END (DOCUMENT|IMAGE)\]", re.DOTALL)


def extract_user_paths(description: str) -> tuple[list[str], list[str]]:
    """
    Pull paths the user typed in their description. Returns (read_globs, write_globs).
    Each path is converted to a recursive glob ('foo/**') for the manifest.
    A path inside an attached file's text was not typed by the user and is left out.

    Heuristic for read vs write — write verbs in the surrounding ±60 chars
    of the path token bump it into write_globs (which also implies readable).
    Paths matching _PATH_BLOCKLIST_SUBSTRINGS are dropped entirely.
    """
    description = _ATTACHED_TEXT.sub(" ", description or "")
    if not description:
        return [], []
    seen: set[str] = set()
    reads: list[str] = []
    writes: list[str] = []
    write_verbs = ("save", "write", "download", "output", "generate", "export",
                   "store", "dump", "log to", "create at", "into")

    desc_lower = description.lower()
    for m in (_WINDOWS_PATH_TOKEN if codec_portable.WINDOWS else _PATH_TOKEN).finditer(description):
        raw = _normalize_path(m.group("path"))
        if not raw or raw in seen:
            continue
        if _is_path_blocklisted(raw):
            continue
        seen.add(raw)

        start = max(0, m.start() - 60)
        end   = min(len(description), m.end() + 60)
        window = desc_lower[start:end]
        looks_writey = any(v in window for v in write_verbs)

        glob = raw + "/**"
        if looks_writey:
            writes.append(glob)
            reads.append(glob)  # writable implies readable
        else:
            reads.append(glob)
    return reads, writes


def merge_user_paths_into_manifest(plan, description: str) -> int:
    """
    Inject paths the user typed into the plan's permission_manifest.
    Returns the number of paths added. Idempotent — won't re-add duplicates.
    """
    reads, writes = extract_user_paths(description)
    if not reads and not writes:
        return 0
    pm = plan.permission_manifest
    existing_reads  = set(pm.read_paths or [])
    existing_writes = set(pm.write_paths or [])
    added = 0
    for r in reads:
        if r not in existing_reads:
            pm.read_paths.append(r)
            existing_reads.add(r)
            added += 1
    for w in writes:
        if w not in existing_writes:
            pm.write_paths.append(w)
            existing_writes.add(w)
            added += 1
    return added


def _reserve_agent(title: str,
                   notification_channels: Optional[List[str]] = None) -> Tuple[str, Optional[Path]]:
    """Fast synchronous half of agent creation: mint an agent_id, create the
    human-browseable project folder, write the initial draft_pending manifest
    + empty state. No LLM calls — safe to run inline in an HTTP handler.

    Split out of create_agent() (2026-07) so a caller (the /api/agents route)
    can return agent_id to the UI immediately and run the slow half
    (_finish_draft — Qwen + possible clarifying-question wait) in a
    background thread, instead of blocking the HTTP request. Previously the
    whole thing ran inline: if Qwen ever asked a clarifying question the
    request would hang for up to 10 minutes with the UI just spinning."""
    agent_id = _new_agent_id()
    try:
        project_dir = create_project_folder(title, agent_id)
    except Exception as e:
        log.warning("[%s] project folder creation failed: %s", agent_id, e)
        project_dir = None

    manifest = {
        "agent_id": agent_id,
        "title": title[:120],
        "status": "draft_pending",
        "created_at": _now_iso(),
        "updated_at": _now_iso(),
        "notification_channels": notification_channels or ["pwa"],
        "project_dir": str(project_dir) if project_dir else None,
    }
    save_manifest(agent_id, manifest)
    save_state(agent_id, {"current_checkpoint": 0})
    return agent_id, project_dir


def _finish_draft(agent_id: str, description: str, project_dir: Optional[Path],
                  registry=None, _reraise: bool = False) -> None:
    """Slow half of agent creation: draft the plan (with the clarification
    loop — may block on codec_ask_user for up to its deadline), persist on
    success, or mark plan_failed on any failure. Never raises unless
    `_reraise=True` (set by the synchronous create_agent() wrapper below, for
    direct/script callers that want the old blocking + exception contract) —
    the background-thread caller relies on this to leave the agent in a
    terminal-for-drafting status instead of dying silently."""
    cid = secrets.token_hex(6)
    try:
        plan = draft_plan_with_clarification(agent_id, description, registry=registry,
                                              project_dir=project_dir)
    except DescriptionTooVagueError as e:
        set_status(agent_id, "plan_failed", reason=f"too_vague: {e}")
        _audit(AGENT_PLAN_REJECTED, "codec-agent-plan",
               f"plan failed (vague): {e}", correlation_id=cid,
               outcome="warning", level="warning",
               extra={"agent_id": agent_id, "reason": "too_vague"})
        if _reraise:
            raise
        return
    except (PlanValidationError, QwenUnavailableError) as e:
        set_status(agent_id, "plan_failed", reason=str(e))
        _audit(AGENT_PLAN_REJECTED, "codec-agent-plan",
               f"plan failed: {e}", correlation_id=cid,
               outcome="error", level="error",
               extra={"agent_id": agent_id, "reason": str(e)[:200]})
        if _reraise:
            raise
        return
    except Exception as e:
        # Defense in depth: an unhandled exception in a background thread
        # would otherwise die silently, leaving the agent stuck in
        # draft_pending forever with no explanation.
        log.exception("[%s] unhandled exception drafting plan", agent_id)
        set_status(agent_id, "plan_failed", reason=f"unhandled:{type(e).__name__}:{str(e)[:150]}")
        _audit(AGENT_PLAN_REJECTED, "codec-agent-plan",
               f"plan failed (unhandled): {e}", correlation_id=cid,
               outcome="error", level="error",
               extra={"agent_id": agent_id, "reason": "unhandled_exception"})
        if _reraise:
            raise
        return

    # Auto-grant: paths the user explicitly typed in their description go
    # into the manifest before approval. Reduces "blocked_on_permission"
    # mid-run when the user's own message already authorized them.
    try:
        injected = merge_user_paths_into_manifest(plan, description)
        if injected:
            log.info("[%s] auto-injected %d user-typed path(s) into manifest",
                     agent_id, injected)
    except Exception as e:
        log.warning("[%s] user-path extraction failed: %s", agent_id, e)

    # Persist plan + transition status
    save_plan(plan)
    set_status(agent_id, "awaiting_approval")

    _audit(AGENT_PLAN_DRAFTED, "codec-agent-plan",
           f"plan drafted for {agent_id}", correlation_id=cid,
           extra={
               "agent_id": agent_id,
               "checkpoint_count": len(plan.checkpoints),
               "estimated_duration_minutes": plan.estimated_duration_minutes,
               "skills_count": len(plan.permission_manifest.skills),
               "domains_count": len(plan.permission_manifest.network_domains),
           })


def create_agent(title: str, description: str,
                 registry=None,
                 notification_channels: Optional[List[str]] = None) -> str:
    """Top-level SYNCHRONOUS entry point (direct/script callers — tests, the
    REPL, etc.). Drafts a plan, persists to disk, emits audit. Returns the
    new agent_id. Status after this call: awaiting_approval (or plan_failed
    on validation error, which also re-raises).

    HTTP callers should use _reserve_agent() + a background thread running
    _finish_draft() instead (see routes/agents.py) — this blocking form is
    NOT used by the /api/agents route because a clarifying-question round
    can take up to 10 minutes and must not hang the HTTP request.

    Phase 3.5: ALSO creates a human-browseable project folder under
    ~/codec-projects/<slug>/ (or the configured project_root_dir). The
    plan's permission_manifest.write_paths defaults to this folder, so
    files the agent creates land where the user can open them in an IDE.
    """
    agent_id, project_dir = _reserve_agent(title, notification_channels)
    _finish_draft(agent_id, description, project_dir, registry=registry, _reraise=True)
    return agent_id


def approve_plan(agent_id: str) -> Dict[str, Any]:
    """Transition awaiting_approval → approved. Computes plan_hash for
    Step 9 tamper detection. Writes grants.json (= full manifest by
    default — Step 8 doesn't yet support partial grants; approve == all)."""
    try:
        plan = load_plan(agent_id)
    except ValueError as e:
        # P-098: a plan.json that asks for a blocked path (or is malformed) is
        # refused before any grant is written.
        raise PlanValidationError(str(e)) from e
    if plan is None:
        raise ValueError(f"no plan found for {agent_id!r}")
    blocked = _blocked_manifest_paths(plan.permission_manifest)
    if blocked:
        raise PlanValidationError(f"plan asks for a blocked path: {blocked[0]}")

    # Re-validate skills against registry (skills may have been deleted between draft & approval)
    ok, missing = validate_plan_skills(plan)
    if not ok:
        raise PlanValidationError(
            f"plan references skills no longer in registry: {missing}"
        )

    plan_hash = compute_plan_hash(plan)

    # Compute auto_approved subset for UI rendering
    global_grants = load_global_grants()
    auto_approved: Dict[str, List[str]] = {}
    for kind in ("network_domains", "read_paths", "write_paths", "skills"):
        plan_items = getattr(plan.permission_manifest, kind)
        global_items = set(global_grants.get(kind, []))
        approved_via_global = [item for item in plan_items if item in global_items]
        if approved_via_global:
            auto_approved[kind] = approved_via_global

    grants = {
        "schema": GRANTS_SCHEMA_VERSION,  # B-13: real version constant (was a bare literal)
        "agent_id": agent_id,
        "approved_at": _now_iso(),
        "auto_approved": auto_approved,
        **asdict(plan.permission_manifest),
    }
    # E-02 (owner, 12 Nov 2026): the plan gets only the network domains it lists.
    # No "*" is added at approval any more (#227 granted it to every plan that
    # browsed). A host the plan did not list blocks the run (blocked_on_permission)
    # and the owner can grant it from the Inbox (POST /api/agents/{id}/grant).
    save_grants(agent_id, grants)

    # B-9: stamp the hashes AND flip status to approved in ONE atomic, flock-
    # protected write. grants_hash (B-4) covers grants.json — the file that
    # actually gates execution — alongside plan_hash. Folding both into the
    # set_status `extra=` payload removes the crash window where status=approved
    # could persist without a hash (which bricks run-start tamper detection).
    set_status(agent_id, "approved", extra={
        "plan_hash": plan_hash,
        "grants_hash": compute_grants_hash(agent_id),
        "approved_at": _now_iso(),
    })

    cid = secrets.token_hex(6)
    _audit(AGENT_PLAN_APPROVED, "codec-agent-plan",
           f"plan approved for {agent_id}",
           correlation_id=cid,
           extra={
               "agent_id": agent_id, "plan_hash": plan_hash,
               "checkpoint_count": len(plan.checkpoints),
               "skills_count": len(plan.permission_manifest.skills),
               "domains_count": len(plan.permission_manifest.network_domains),
           })

    return grants


def reject_plan(agent_id: str, reason: str = "") -> None:
    """Transition awaiting_approval → rejected. Plan dir kept for review/TTL."""
    set_status(agent_id, "rejected", reason=reason or "no reason")

    cid = secrets.token_hex(6)
    _audit(AGENT_PLAN_REJECTED, "codec-agent-plan",
           f"plan rejected for {agent_id}: {reason[:80]}",
           correlation_id=cid, outcome="warning",
           extra={"agent_id": agent_id, "reason": reason[:200]})


def revise_plan(agent_id: str, edited_plan_dict: Dict[str, Any],
                registry=None) -> Plan:
    """User submitted an edited plan. Re-validate against registry.
    On success: persist new plan, transition awaiting_approval → revised
    → awaiting_approval (immediately) so user re-reviews."""
    edited_plan_dict.setdefault("schema", PLAN_SCHEMA_VERSION)
    edited_plan_dict.setdefault("agent_id", agent_id)

    try:
        plan = plan_from_dict(edited_plan_dict)
    except (KeyError, ValueError, TypeError) as e:
        raise PlanValidationError(f"edited plan schema invalid: {e}")

    ok, missing = validate_plan_skills(plan, registry=registry)
    if not ok:
        raise PlanValidationError(f"edited plan references unknown skills: {missing}")

    save_plan(plan)
    # Transition: awaiting_approval → revised → back to awaiting_approval
    set_status(agent_id, "revised")
    set_status(agent_id, "awaiting_approval")

    cid = secrets.token_hex(6)
    _audit(AGENT_PLAN_REVISED, "codec-agent-plan",
           f"plan revised for {agent_id}", correlation_id=cid,
           extra={
               "agent_id": agent_id,
               "checkpoint_count": len(plan.checkpoints),
           })

    return plan
