"""CODEC Skill Sandbox — execute skills in restricted subprocess with macOS sandbox-exec.

Skills run in an isolated subprocess with:
- Network access denied by default (unless SKILL_PERMISSIONS includes "network")
- File writes restricted to ~/.codec/skill_output/ and /private/tmp
- Programs may fork and run only from /usr, /opt/homebrew and the Python framework
  (process spawning is restricted, not denied)
- CPU timeout (10s) and memory limit (256MB)
"""
import contextlib
import json
import logging
import os
import subprocess
import tempfile
import time

import codec_portable

log = logging.getLogger("codec_sandbox")

NOT_ON_WINDOWS = "Running this needs a sandbox that CODEC does not have on Windows yet."

SANDBOX_PROFILE_PATH = os.path.expanduser("~/.codec/sandbox.sb")
SKILL_OUTPUT_DIR = os.path.expanduser("~/.codec/skill_output")
_CODEC_DIR = os.path.expanduser("~/.codec")

# Default sandbox profile — deny-all with targeted allows
_SANDBOX_PROFILE_TEMPLATE = """\
(version 1)
(deny default)

;; Allow reading most files (skills need imports)
(allow file-read*)

{read_deny_rules}
;; Allow writing ONLY to skill output dir and temp
(allow file-write*
    (subpath "{skill_output}")
    (subpath "/private/tmp"){extra_write})

;; Allow process execution (Python interpreter)
(allow process-exec
    (subpath "/usr")
    (subpath "/opt/homebrew")
    (subpath "/Library/Frameworks/Python.framework"){shell_exec})

;; Allow fork (needed for subprocess within Python)
(allow process-fork)

;; Sysctl for Python startup
(allow sysctl-read)

;; Mach lookups needed by Python
(allow mach-lookup
    (global-name "com.apple.system.logger"))

{network_rules}
"""

_NETWORK_ALLOW = """\
;; Network access granted via SKILL_PERMISSIONS
(allow network-outbound)
(allow network-inbound)
(allow system-socket)
"""

_NETWORK_DENY = """\
;; Network access denied — skill has no "network" permission
(deny network-outbound)
(deny network-inbound)
"""

# C3 (Fix #3): targeted read-denies layered AFTER the broad (allow file-read*).
# SBPL is last-match-wins, so these win over the broad allow for these specific
# paths while leaving stdlib / site-packages / interpreter reads working (the
# "don't break legitimate imports" constraint). Closes the python_exec /
# sandboxed-skill secret-exfil vector: ~/.ssh, ~/.aws, ~/.gnupg, ~/.config/gh,
# the macOS Keychain dirs, and the ~/.codec OAuth-token + fallback-secret files.
# NOTE: config.json is deliberately NOT denied — a sandboxed skill may
# `import codec_config`, which reads it at import time (its secrets are
# Keychain-backed since PR-2B, so config.json is no longer a secret store).
_READ_DENY_TEMPLATE = """\
;; C3: deny reads of credential / secret paths (last-match-wins over the
;; broad allow above). Leaves stdlib imports intact.
(deny file-read*
    (subpath "{home}/.ssh")
    (subpath "{home}/.aws")
    (subpath "{home}/.gnupg")
    (subpath "{home}/.config/gh")
    (subpath "{home}/Library/Keychains")
    (subpath "/Library/Keychains")
    (literal "{codec_dir}/oauth_state.json")
    (literal "{codec_dir}/secret.key")
    (literal "{codec_dir}/secrets.enc.json"))
"""


def _ensure_dirs():
    os.makedirs(SKILL_OUTPUT_DIR, exist_ok=True)
    os.makedirs(os.path.dirname(SANDBOX_PROFILE_PATH), exist_ok=True)


# The temp writes every profile had before P-030 (python_exec, sandboxed skills).
_VAR_FOLDERS_WRITE = '\n    (subpath "/private/var/folders")'
# The crew shell drops that and may write /dev/null only (`cmd > /dev/null`).
_SHELL_WRITE = '\n    (literal "/dev/null")'

# P-030 part 2 (owner decision D-17, 29 Oct 2026): the crew / custom-agent
# shell_execute tool runs `/bin/sh -c <cmd>` inside this profile. /bin holds sh
# and the basic tools (ls, cat, echo); /usr/bin is already covered by /usr.
# Only that caller asks for it (allow_shell=True); python_exec never does.
_SHELL_EXEC = '\n    ;; crew shell_execute only (P-030): /bin/sh and the /bin tools\n    (subpath "/bin")'


def _sbpl_quote(path: str) -> str:
    """Escape a path for an SBPL string, so a quote or backslash in a folder
    name cannot end the string and add rules. A no-op for ordinary paths."""
    return str(path).replace("\\", "\\\\").replace('"', '\\"')


def _write_sandbox_profile(allow_network: bool = False, *, home: str = None,
                           profile_path: str = None, output_dir: str = None,
                           allow_shell: bool = False) -> str:
    """Write a sandbox.sb profile and return its path.

    With no keyword arguments this writes exactly the profile python_exec and
    the sandboxed skills always had: ~/.codec/sandbox.sb, writes in
    ~/.codec/skill_output and the temp folders, the real home's secret folders
    unreadable.

    P-030 part 2 (owner decision D-17): the crew shell passes its own folders.
      home         -- the folder whose .ssh, .aws, .gnupg, .config/gh,
                      Library/Keychains and .codec secret files are unreadable
      profile_path -- where the profile file is written
      output_dir   -- the one folder (besides /private/tmp) that may be written
      allow_shell  -- also lets /bin programs start (/bin/sh, ls, cat ...) and
                      drops the /private/var/folders write, so a shell command
                      writes only in output_dir, /private/tmp and /dev/null
    """
    if home is None:
        home, codec_dir = os.path.expanduser("~"), _CODEC_DIR
    else:
        codec_dir = os.path.join(home, ".codec")
    profile_path = profile_path or SANDBOX_PROFILE_PATH
    output_dir = output_dir or SKILL_OUTPUT_DIR
    os.makedirs(output_dir, exist_ok=True)
    os.makedirs(os.path.dirname(profile_path) or ".", exist_ok=True)
    network_rules = _NETWORK_ALLOW if allow_network else _NETWORK_DENY
    read_deny_rules = _READ_DENY_TEMPLATE.format(
        home=_sbpl_quote(home),
        codec_dir=_sbpl_quote(codec_dir),
    )
    profile = _SANDBOX_PROFILE_TEMPLATE.format(
        skill_output=_sbpl_quote(output_dir),
        network_rules=network_rules,
        read_deny_rules=read_deny_rules,
        extra_write=_SHELL_WRITE if allow_shell else _VAR_FOLDERS_WRITE,
        shell_exec=_SHELL_EXEC if allow_shell else "",
    )
    with open(profile_path, "w") as f:
        f.write(profile)
    return profile_path


@contextlib.contextmanager
def per_call_profile(allow_network: bool = False):
    """Write a profile file for one sandboxed run, yield its path, delete it after.

    Each run gets its own file (0600) next to SANDBOX_PROFILE_PATH, in ~/.codec,
    which the sandbox cannot write. Two runs that start together with different
    network rules can no longer overwrite each other's profile, which they could
    when every run rewrote ~/.codec/sandbox.sb (known issue 2026-09-28). The
    profile text is exactly what _write_sandbox_profile(allow_network) writes.
    """
    folder = os.path.dirname(SANDBOX_PROFILE_PATH)
    os.makedirs(folder, exist_ok=True)
    fd, path = tempfile.mkstemp(prefix="sandbox-", suffix=".sb", dir=folder)
    os.close(fd)
    try:
        _write_sandbox_profile(allow_network=allow_network, profile_path=path)
        yield path
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def _parse_permissions(skill_path: str) -> list:
    """Extract SKILL_PERMISSIONS from a skill file via AST (no import)."""
    import ast
    try:
        with open(skill_path, "r") as f:
            tree = ast.parse(f.read(), filename=skill_path)
        for node in ast.iter_child_nodes(tree):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == "SKILL_PERMISSIONS":
                        return ast.literal_eval(node.value)
    except Exception:
        pass
    return []


def run_skill_sandboxed(
    skill_path: str,
    task: str,
    app: str = "",
    ctx: str = "",
    timeout: int = 10,
    max_mem_mb: int = 256,
) -> tuple[bool, str]:
    """Execute a skill in a sandboxed subprocess.

    Returns (success: bool, result_or_error: str).
    """
    if codec_portable.WINDOWS:
        return False, NOT_ON_WINDOWS
    if not os.path.exists(skill_path):
        return False, f"Skill not found: {skill_path}"

    # Parse permissions from skill file
    permissions = _parse_permissions(skill_path)
    allow_network = "network" in permissions

    # AST safety check first
    try:
        from codec_config import is_dangerous_skill_code
        with open(skill_path, "r") as f:
            code = f.read()
        is_bad, reason = is_dangerous_skill_code(code)
        if is_bad:
            return False, f"BLOCKED by AST validator: {reason}"
    except ImportError:
        pass  # codec_config not available, skip AST check

    # Build wrapper script that imports and runs the skill
    _ensure_dirs()
    result_file = tempfile.NamedTemporaryFile(
        suffix=".json", dir=SKILL_OUTPUT_DIR, delete=False, mode="w"
    )
    result_path = result_file.name
    result_file.close()

    wrapper = f"""\
import sys, os, json, resource

# Resource limits
resource.setrlimit(resource.RLIMIT_CPU, ({timeout}, {timeout}))
try:
    resource.setrlimit(resource.RLIMIT_AS, ({max_mem_mb * 1024 * 1024}, {max_mem_mb * 1024 * 1024}))
except (ValueError, OSError):
    pass  # macOS may not support RLIMIT_AS

# Add skill's parent dir to path
skill_dir = os.path.dirname({repr(skill_path)})
if skill_dir not in sys.path:
    sys.path.insert(0, skill_dir)

# Add repo dir to path for shared imports
repo_dir = os.path.dirname(skill_dir)
if repo_dir not in sys.path:
    sys.path.insert(0, repo_dir)

result_path = {repr(result_path)}
try:
    import importlib.util
    spec = importlib.util.spec_from_file_location("_sandboxed_skill", {repr(skill_path)})
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    output = mod.run({repr(task)}, {repr(app)}, {repr(ctx)})
    with open(result_path, "w") as f:
        json.dump({{"ok": True, "result": str(output) if output else ""}}, f)
except Exception as e:
    with open(result_path, "w") as f:
        json.dump({{"ok": False, "error": str(e)}}, f)
"""

    wrapper_file = tempfile.NamedTemporaryFile(
        suffix=".py", delete=False, mode="w"
    )
    wrapper_file.write(wrapper)
    wrapper_file.close()

    try:
        # Find Python interpreter
        python = "python3"
        for candidate in ["/opt/homebrew/bin/python3.13", "/opt/homebrew/bin/python3", "/usr/bin/python3"]:
            if os.path.exists(candidate):
                python = candidate
                break

        # Execute in sandbox, with a profile file of its own (deleted afterwards)
        with per_call_profile(allow_network=allow_network) as profile_path:
            cmd = ["sandbox-exec", "-f", profile_path, python, wrapper_file.name]
            start = time.time()
            proc = subprocess.run(
                cmd,
                capture_output=True,
                timeout=timeout + 5,  # grace period beyond resource limit
                text=True,
            )
        elapsed = time.time() - start

        # Read result
        if os.path.exists(result_path):
            with open(result_path) as f:
                data = json.load(f)
            if data.get("ok"):
                log.info("Skill %s completed in %.1fs (sandboxed)", os.path.basename(skill_path), elapsed)
                return True, data.get("result", "")
            else:
                return False, data.get("error", "Unknown error")
        else:
            stderr = proc.stderr.strip() if proc.stderr else "No output"
            return False, f"Sandbox execution failed: {stderr}"

    except subprocess.TimeoutExpired:
        return False, f"Skill timed out after {timeout}s"
    except Exception as e:
        return False, f"Sandbox error: {e}"
    finally:
        # Cleanup temp files
        for p in [wrapper_file.name, result_path]:
            try:
                os.unlink(p)
            except OSError:
                pass
