"""Shared state and utilities used by route modules.

Extracted from codec_dashboard.py to avoid circular imports.
Both codec_dashboard.py and routes/*.py import from here.
"""
import os
import json
import ipaddress
import threading
import logging
import uuid
import sqlite3
import time
from datetime import datetime, timedelta

log = logging.getLogger("codec_dashboard")

DASHBOARD_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
import codec_portable
from codec_config_path import config_path  # where config.json is (CODEC_CONFIG_PATH in tests)
TASK_QUEUE = os.path.expanduser("~/.codec/task_queue.txt")
try:
    from codec_config import DB_PATH as _db_path
    DB_PATH = _db_path
except ImportError:
    DB_PATH = os.path.expanduser("~/.codec/memory.db")
AUDIT_LOG = os.path.expanduser("~/.codec/audit.log")
NOTIFICATIONS_PATH = os.path.expanduser("~/.codec/notifications.json")

_NO_CACHE = {"Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache"}


def _get_skills_dir():
    """Single source of truth for skills directory -- loads from codec_config."""
    try:
        from codec_config import SKILLS_DIR
        return SKILLS_DIR
    except ImportError:
        return os.path.join(DASHBOARD_DIR, "skills")


def _audit_event(event: str, *, outcome: str = "ok", level: str | None = None,
                 message: str | None = None, **fields) -> None:
    """Emit a structured, HMAC-signed audit line via codec_audit.

    Routes used to append raw f-strings straight to ~/.codec/audit.log,
    bypassing the PR-2E envelope — no HMAC, no secret redaction, not even JSON.
    Nine auth events (AUTH_SUCCESS, AUTH_FAILED, TOTP_*), the ones an intruder
    would most want to edit, were the only UNSIGNED lines in the log, and they
    made `verify_audit_log()` report the operator's own log as tampered
    (broken_lines=2, integrity_ok=False on 2026-08-27). This is the only writer
    routes may use.
    """
    # `error` / `error_type` are reserved top-level envelope fields; codec_audit
    # refuses to accept them via extra, so route them to the real slots.
    error = fields.pop("error", None)
    error_type = fields.pop("error_type", None)
    try:
        from codec_audit import audit
        audit(event=event, source="codec-dashboard", outcome=outcome, level=level,
              message=message, error=str(error) if error is not None else None,
              error_type=error_type,
              extra={k: v for k, v in fields.items() if v is not None} or None)
    except Exception:
        logging.getLogger("codec.routes").warning("audit emit failed for %s", event)


def _audit_write(line: str) -> None:
    """DEPRECATED shim: legacy `[ts] KIND: detail` strings become envelope
    lines. Kept so a missed or third-party caller can never append plaintext
    to the signed log again; every in-repo caller uses _audit_event directly.
    """
    text = (line or "").strip()
    kind, _, detail = text.partition(": ")
    kind = kind.split("] ", 1)[-1].strip().lower() or "legacy_audit_line"
    _audit_event(kind, detail=detail or None, legacy=True)


# ── Notification helpers ──

_notif_lock = threading.Lock()


def _load_notifications():
    """Load notifications from disk. A missing file is an empty list and nothing
    is written (P-035: no invented sample reports). A file that does not parse,
    or is not a list, is copied aside and read as empty; the file itself is left
    for the next real write."""
    try:
        with open(NOTIFICATIONS_PATH) as f:
            data = json.load(f)
    except FileNotFoundError:
        return []
    except ValueError:   # not JSON, or not UTF-8
        _set_aside_unreadable_notifications()
        return []
    if not isinstance(data, list):
        _set_aside_unreadable_notifications()
        return []
    return data


def _set_aside_unreadable_notifications() -> None:
    """Copy an unreadable notifications file to `<file>.corrupt-<its mtime>`. The
    name comes from the file's own time, so every poll of the same file makes one
    copy. Never raises."""
    try:
        import shutil
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(os.path.getmtime(NOTIFICATIONS_PATH)))
        dest = f"{NOTIFICATIONS_PATH}.corrupt-{stamp}"
        if not os.path.exists(dest):
            shutil.copy2(NOTIFICATIONS_PATH, dest)
            log.warning("notifications file could not be read; a copy is at %s", dest)
    except OSError as e:
        log.warning("notifications file could not be read or copied aside: %s", e)


_NOTIF_CAP = 500   # M-1: keep the most recent N (list is newest-first)


def _write_notifications(notifications):
    """Persist notifications list to disk. C-3: atomic write (no half-written file
    for a concurrent reader → no fake-sample reseed). M-1: cap to the most-recent
    _NOTIF_CAP entries so the file can't grow unbounded."""
    import codec_jsonstore
    codec_jsonstore.atomic_write_json(NOTIFICATIONS_PATH, notifications[:_NOTIF_CAP])


def _save_notification(title, body, status="success", schedule_id=None):
    """Create and persist a new notification, returning its id."""
    notif = {
        "id": f"notif_{uuid.uuid4().hex[:10]}",
        "type": "task_report",
        "title": title,
        "body": body,
        "status": status,
        "created": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
        "read": False,
        "schedule_id": schedule_id
    }
    # Fix #9: the notification writers run in separate PM2 daemons (dashboard,
    # scheduler, heartbeat, autopilot) that don't share _notif_lock. Hold the
    # cross-process file_lock across the load->insert->write so they can't
    # clobber each other (matches the codec_ask_user notification pairing).
    import codec_jsonstore
    with _notif_lock, codec_jsonstore.file_lock(NOTIFICATIONS_PATH):
        notifications = _load_notifications()
        notifications.insert(0, notif)
        _write_notifications(notifications)
    return notif["id"]


# ── Biometric (Touch ID) Auth ──

def _load_cfg():
    try:
        with open(config_path()) as f:
            return json.load(f)
    except Exception as e:
        if not codec_portable.WINDOWS or isinstance(e, FileNotFoundError):
            return {}
        # PowerShell and Notepad can save the file in a form json refuses: that must not open the page to every account.
        log.critical("config.json could not be read (%s): the login is on until it can", type(e).__name__)
        return {"auth_enabled": True}

_bio_cfg = _load_cfg()
AUTH_ENABLED = _bio_cfg.get("auth_enabled", False)
AUTH_SESSION_HOURS = _bio_cfg.get("auth_session_hours", 24)
AUTH_BINARY = os.path.join(DASHBOARD_DIR, "codec_auth", "codec_auth")
AUTH_PIN_HASH = _bio_cfg.get("auth_pin_hash", "")
# Touch ID for phone/tunnel visitors (the prompt still appears on this Mac).
# Off by default since the 27 Sep 2026 audit; turn on only when the tunnel
# hostname sits behind an access gate such as Cloudflare Access.
AUTH_TOUCHID_REMOTE = bool(_bio_cfg.get("auth_touchid_remote", False))
AUTH_COOKIE_NAME = "codec_session"

# Persistent session store
_SESSION_FILE = os.path.expanduser("~/.codec/.auth_sessions.json")
_auth_sessions = {}
_auth_lock = threading.Lock()
_e2e_keys = {}
_E2E_KEYS_FILE = os.path.expanduser("~/.codec/.e2e_keys.json")


def _load_e2e_keys():
    """Load E2E keys from disk so they survive PM2 restarts."""
    global _e2e_keys
    try:
        import base64
        if os.path.isfile(_E2E_KEYS_FILE):
            with open(_E2E_KEYS_FILE) as f:
                raw = json.load(f)
            for tok, key_b64 in raw.items():
                _e2e_keys[tok] = base64.b64decode(key_b64)
            log.info("Restored %d E2E key(s) from disk", len(_e2e_keys))
    except Exception as e:
        log.warning("Could not load E2E keys: %s", e)


def _save_e2e_keys():
    """Persist E2E keys to disk. Only keep keys for active sessions.
    P-082: atomic replace, 0600 from creation, same bytes as before."""
    try:
        import base64
        import codec_jsonstore
        os.makedirs(os.path.dirname(_E2E_KEYS_FILE), mode=0o700, exist_ok=True)
        raw = {}
        for tok, key_bytes in _e2e_keys.items():
            if tok in _auth_sessions:
                raw[tok] = base64.b64encode(key_bytes).decode()
        codec_jsonstore.atomic_write_json(_E2E_KEYS_FILE, raw, indent=None)
    except Exception as e:
        log.warning("Could not save E2E keys: %s", e)


def _load_sessions():
    """Load sessions from disk on startup."""
    global _auth_sessions
    try:
        if os.path.isfile(_SESSION_FILE):
            with open(_SESSION_FILE) as f:
                raw = json.load(f)
            now = datetime.now()
            for tok, data in raw.items():
                created = datetime.fromisoformat(data["created"])
                if now - created < timedelta(hours=AUTH_SESSION_HOURS):
                    _auth_sessions[tok] = {
                        "created": created,
                        "ip": data.get("ip", "unknown"),
                        "method": data.get("method", "unknown"),
                    }
            log.info("Restored %d auth session(s) from disk", len(_auth_sessions))
    except Exception as e:
        log.warning("Could not load auth sessions: %s", e)


def _save_sessions():
    """Persist current sessions to disk. Caller must hold _auth_lock.
    P-082: atomic replace, 0600 from creation, same bytes as before."""
    try:
        import codec_jsonstore
        os.makedirs(os.path.dirname(_SESSION_FILE), mode=0o700, exist_ok=True)
        raw = {}
        for tok, data in _auth_sessions.items():
            raw[tok] = {
                "created": data["created"].isoformat(),
                "ip": data.get("ip", "unknown"),
                "method": data.get("method", "unknown"),
            }
        codec_jsonstore.atomic_write_json(_SESSION_FILE, raw, indent=None)
    except Exception as e:
        log.warning("Could not save auth sessions: %s", e)


# Load on import
_load_sessions()
_load_e2e_keys()


def _is_auth_compiled():
    if codec_portable.WINDOWS:  # the helper is a Mac program, and os.access says yes to every file there
        return False
    return os.path.isfile(AUTH_BINARY) and os.access(AUTH_BINARY, os.X_OK)


def _auth_available():
    """Check if any auth method is available (Touch ID binary or PIN configured)."""
    if codec_portable.WINDOWS:  # a login switched on without a PIN stays shut, never open
        return True
    return _is_auth_compiled() or bool(AUTH_PIN_HASH)


_totp_last_read = False


def _is_totp_enabled():
    """Check if TOTP 2FA is configured and not disabled. A config.json that cannot be read
    keeps the last answer: a damaged file must not switch the second login step off."""
    global _totp_last_read
    try:
        with open(config_path()) as f:
            cfg = json.load(f)
        _totp_last_read = bool(cfg.get("totp_secret")) and not cfg.get("totp_disabled", False)
    except FileNotFoundError:
        return False
    except Exception as e:
        log.warning("config.json not readable (%s): two-step login stays %s",
                    type(e).__name__, "on" if _totp_last_read else "off")
    return _totp_last_read


def _session_token_valid(token) -> bool:
    """Core session validity: the token exists, is unexpired, and is
    TOTP-verified when TOTP is enabled. Re-audit N5: the old ?s= query-param
    fallback skipped the TOTP check; that fallback is gone (audit 2026-09-27),
    and the session cookie is the only way in."""
    if not token:
        return False
    with _auth_lock:
        session = _auth_sessions.get(token)
        if not session:
            return False
        if datetime.now() - session["created"] > timedelta(hours=AUTH_SESSION_HOURS):
            del _auth_sessions[token]
            _save_sessions()
            return False
        if _is_totp_enabled() and not session.get("totp_verified"):
            return False
    return True


def _verify_biometric_session(request):
    """Check if the request has a valid auth session cookie."""
    if not AUTH_ENABLED or not _auth_available():
        return True
    return _session_token_valid(request.cookies.get(AUTH_COOKIE_NAME))


def _is_remote_request(request) -> bool:
    """True when a request did not come directly from this Mac: it came through
    a proxy/tunnel (forwarding headers) or from a non-loopback address.
    An object without peer details (unix socket, in-process test double)
    counts as local, like a peer that is not an IP."""
    headers = getattr(request, "headers", None) or {}
    if headers.get("cf-connecting-ip") or headers.get("x-forwarded-for"):
        return True
    client = getattr(request, "client", None)
    host = getattr(client, "host", "") or ""
    try:
        return not ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False  # not an IP (in-process test client, unix socket)


# ── Database helpers ──

# M-5 (PR-4J): one SQLite connection PER THREAD instead of a single global shared
# across all FastAPI/worker threads. SQLite serializes per-connection, so a shared
# connection queued every read behind every other (and let one thread's uncommitted
# writes leak into another via the shared transaction state). Per-thread + WAL lets
# readers run concurrently (single writer, guarded by busy_timeout). `_db_conns`
# tracks all of them so the dashboard shutdown can close them (checkpoint WAL).
_db_local = threading.local()
_db_conns: list = []
_db_conns_lock = threading.Lock()


def get_db():
    conn = getattr(_db_local, "conn", None)
    if conn is None:
        conn = sqlite3.connect(DB_PATH, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")    # WAL is per-DB (idempotent)
        conn.execute("PRAGMA busy_timeout=5000")   # busy_timeout is PER-CONNECTION
        conn.row_factory = sqlite3.Row
        _db_local.conn = conn
        with _db_conns_lock:
            _db_conns.append(conn)
    return conn


def _close_all_db_conns():
    """Close every per-thread connection (shutdown). WAL is checkpointed on close;
    any remaining handles are reclaimed on process exit. Never raises."""
    with _db_conns_lock:
        for c in _db_conns:
            try:
                c.close()
            except Exception:
                pass
        _db_conns.clear()
    try:
        _db_local.conn = None
    except Exception:
        pass


# ── In-memory job stores ──

_pending_skills: dict = {}
_research_jobs: dict = {}
_research_jobs_lock = threading.Lock()  # re-audit N9: guards add/del of _research_jobs
_agent_jobs: dict = {}
_agent_jobs_lock = threading.Lock()  # guards structural add/del of _agent_jobs (H-4)
_AGENT_JOB_TTL_SECONDS = 86400       # evict terminal jobs older than 24h (H-4)


def _evict_stale_agent_jobs(now=None, ttl_seconds: int = _AGENT_JOB_TTL_SECONDS) -> int:
    """H-4: drop terminal (non-running) crew jobs older than `ttl_seconds`.

    `_agent_jobs` is otherwise never purged → unbounded growth → the dashboard
    hits max_memory_restart and loses all in-flight crew state. Snapshot-iterates
    under `_agent_jobs_lock` so a concurrent add/del can't raise 'dictionary
    changed size during iteration'. A `running` job is never evicted; an entry
    with a missing/unparseable `started` is kept (never lose data on a bad field).
    Returns the number evicted. Never raises.
    """
    now = now if now is not None else datetime.now()
    removed = 0
    try:
        with _agent_jobs_lock:
            for jid, job in list(_agent_jobs.items()):
                if not isinstance(job, dict) or job.get("status") == "running":
                    continue
                started = job.get("started", "")
                try:
                    age = (now - datetime.fromisoformat(started)).total_seconds()
                except (ValueError, TypeError):
                    continue  # unparseable timestamp → keep
                if age > ttl_seconds:
                    _agent_jobs.pop(jid, None)
                    removed += 1
    except Exception as e:
        log.warning("agent-job eviction failed: %s", e)
    return removed


# ── Crew runs survive a dashboard restart (UI P3.8, docs/P3.8-DESIGN.md) ──
# _agent_jobs is written to ~/.codec/agent_jobs.json (0600, atomic) when a run starts,
# ends or is stopped, and read back on first use; one that was still running when the
# dashboard stopped comes back as "interrupted" (its thread is gone).
AGENT_JOBS_PATH = os.path.expanduser("~/.codec/agent_jobs.json")
AGENT_JOBS_KEEP = 50
_agent_jobs_loaded = False


def _ensure_agent_jobs_loaded() -> None:
    global _agent_jobs_loaded
    if _agent_jobs_loaded:
        return
    _agent_jobs_loaded = True
    try:
        with open(AGENT_JOBS_PATH, encoding="utf-8") as f:
            saved = json.load(f)
    except (OSError, ValueError):
        return
    if not isinstance(saved, dict):
        return
    with _agent_jobs_lock:
        for jid, job in saved.items():
            if jid in _agent_jobs or not isinstance(job, dict):
                continue
            if job.get("status") == "running":
                job["status"] = "interrupted"
                job["error"] = "The dashboard restarted while this run was going."
            _agent_jobs[jid] = job


def _save_agent_jobs() -> None:
    """Write the newest AGENT_JOBS_KEEP crew runs (their last 50 progress lines). Never raises."""
    try:
        import codec_jsonstore
        _ensure_agent_jobs_loaded()
        with _agent_jobs_lock:
            snap = {jid: dict(job, progress=list(job.get("progress") or [])[-50:])
                    for jid, job in _agent_jobs.items() if isinstance(job, dict)}
        newest = sorted(snap.items(), key=lambda kv: str(kv[1].get("started") or ""), reverse=True)[:AGENT_JOBS_KEEP]
        codec_jsonstore.atomic_write_json(AGENT_JOBS_PATH, dict(newest), default=str)
    except Exception as e:
        log.warning("agent-job save failed: %s", e)


def _evict_stale_research_jobs(now=None, ttl_seconds: int = _AGENT_JOB_TTL_SECONDS) -> int:
    """re-audit N9: mirror _evict_stale_agent_jobs for _research_jobs, which
    previously had NO lock and NO eviction → unbounded growth (memory leak →
    max_memory_restart) plus a 'dict changed size during iteration' race
    against the deep_research worker. Snapshot-iterates under
    `_research_jobs_lock`; never evicts a `running` job; keeps entries with a
    missing/unparseable `started`. Returns the number evicted. Never raises."""
    now = now if now is not None else datetime.now()
    removed = 0
    try:
        with _research_jobs_lock:
            for jid, job in list(_research_jobs.items()):
                if not isinstance(job, dict) or job.get("status") == "running":
                    continue
                started = job.get("started", "")
                try:
                    age = (now - datetime.fromisoformat(started)).total_seconds()
                except (ValueError, TypeError):
                    continue  # unparseable timestamp → keep
                if age > ttl_seconds:
                    _research_jobs.pop(jid, None)
                    removed += 1
    except Exception as e:
        log.warning("research-job eviction failed: %s", e)
    return removed


# ── Remote command approval (dashboard/phone) ──
_pending_approvals: dict = {}  # {approval_id: {command, action, is_dangerous, explanation, timestamp, status}}
_approval_lock = threading.Lock()
_APPROVAL_TTL_SECONDS = 120          # delete approvals older than 120s, any status (H-6)


def _evict_expired_approvals(now=None, ttl_seconds: int = _APPROVAL_TTL_SECONDS) -> int:
    """H-6: delete `_pending_approvals` entries older than `ttl_seconds`, any
    status. The auto-expire path only marked status='expired' and never deleted,
    so the dict grew unbounded. CALLER MUST HOLD `_approval_lock` (the dashboard
    endpoints call this inside their existing `with _approval_lock:`). Snapshot-
    iterates the keys to delete. Returns the number evicted. Never raises."""
    now = now if now is not None else time.time()
    removed = 0
    try:
        stale = [aid for aid, a in _pending_approvals.items()
                 if now - (a.get("timestamp", 0) or 0) > ttl_seconds]
        for aid in stale:
            _pending_approvals.pop(aid, None)
            removed += 1
    except Exception as e:
        log.warning("approval eviction failed: %s", e)
    return removed

# PIN brute-force rate limiting
_pin_attempts: dict = {}

# Agents directory
_AGENTS_DIR = os.path.expanduser("~/.codec/agents")
os.makedirs(_AGENTS_DIR, exist_ok=True)
