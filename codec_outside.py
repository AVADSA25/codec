"""Outside callers, approvals and handoffs (docs/GATE-HANDSHAKE-DESIGN.md).

A local program that may ask the owner something is an outside caller with its own
key (today only Gate, the browser lane). CODEC answers it exactly as the Bastian
broker did: write approvals bound to a digest of the write and used once, handoff
notices for a wall the owner clears himself, and a capped mail to his own address.

Stores, all 0600 and written atomically under `codec_jsonstore.file_lock`:
- CALLERS_PATH: each caller's key as a SHA-256 hash (never the key), plus the mail log.
- APPROVALS_PATH: open approvals (digest and sentence, never the params), plus the asks log.
- HANDOFFS_PATH: open handoffs with their two links (server-side only), plus the notices log.

Nothing here approves: `approve` is called by the owner route after a passkey check.
Audit lines carry ids, codes, names and counts only: never a sentence, params, link or token.
Kill switch: OUTSIDE_APPROVALS_ENABLED=false.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import tempfile
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import codec_jsonstore
import codec_portable
from codec_config_path import config_path

CALLERS_PATH = os.path.expanduser("~/.codec/outside_callers.json")
APPROVALS_PATH = os.path.expanduser("~/.codec/outside_approvals.json")
HANDOFFS_PATH = os.path.expanduser("~/.codec/outside_handoffs.json")

# Callers the owner may add, with their defaults (config.json outside.callers.<name> overrides).
KNOWN_CALLERS: Dict[str, Dict[str, str]] = {
    "gate": {"key_file": "~/.gate/codec-caller.key", "live_origin": "http://127.0.0.1:8788",
             "cli": "~/gate/bin/gate"},
}

# The broker's limits (Bastian kit/gate_daemon.py WriteApprovals and Notices).
SITE = re.compile(r"[a-z0-9][a-z0-9-]{0,40}")
ACTION = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,27}")
PRINCIPAL = re.compile(r"[A-Za-z0-9._-]{1,40}")
ID = re.compile(r"[0-9a-f]{32}")
HOST = re.compile(r"[a-z0-9](?:[a-z0-9.-]{0,78}[a-z0-9])?")
MAX_SUMMARY, MAX_PARAMS, KEEP = 300, 4000, 200
APPROVAL_TTL_S, GRACE_S = 600, 60
ASKS_PER_HOUR, ASKS_PER_HOUR_ALL = 10, 20
WALLS = ("captcha", "challenge", "login")
NOTICES_PER_HOUR, NOTICES_PER_DAY = 6, 20
MAIL_PER_DAY, MAX_SUBJECT, MAX_TEXT = 5, 200, 20000
_ONE_LINE_BAD = re.compile(r"[\x00-\x1f\x7f  ]")
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63})+")

# A dot between two words, the last one of letters only (evil.example, README.md), a scheme, www. or a
# bare IP address: what a chat program would show as something to tap on. Copied from the broker.
_DOMAIN = re.compile(r"(?:[^\W_](?:[\w-]*[^\W_])?\.)+[^\W\d_]{2,24}(?![^\W_])")
_SCHEME = re.compile(r"[a-z][a-z0-9+.-]*:/|\b(?:mailto|tel|tg|javascript|data):|\bwww\.|\b\d{1,3}(?:\.\d{1,3}){3}\b", re.I)


class Refused(Exception):
    """A refusal with one of the broker's codes: pending, denied, expired, used, mismatch,
    unknown, rate, refused, invalid, unavailable."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def known_callers() -> List[str]:
    """The callers the owner may add on this computer. None on Windows: Gate runs on a Mac only."""
    return [] if codec_portable.WINDOWS else sorted(KNOWN_CALLERS)


def enabled() -> bool:
    return os.environ.get("OUTSIDE_APPROVALS_ENABLED", "true").strip().lower() not in ("0", "false", "no", "off")


def holds_link(text: str) -> bool:
    text = str(text)
    return bool(_SCHEME.search(text) or _DOMAIN.search(text))


def digest(site: str, action: str, params: dict, summary: str) -> str:
    """The broker's binding, byte for byte."""
    raw = json.dumps([site, action, params, summary], sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _audit(event: str, extra: Dict[str, Any], level: str = "info", outcome: str = "ok") -> None:
    try:
        from codec_audit import log_event
        log_event(event, "codec-outside", event.replace("_", " "), extra=extra, level=level, outcome=outcome)
    except Exception:
        pass


def _push(kind: str) -> None:
    try:
        import codec_push
        codec_push.notify(kind)
    except Exception:
        pass


# ── stores ──────────────────────────────────────────────────────────────────

def _read(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    codec_jsonstore.atomic_write_json(path, data)


def _times(log: Any, horizon: float, now: float) -> List[list]:
    """The [name, time] entries of a rate log newer than `horizon` seconds."""
    return [e for e in (log if isinstance(log, list) else [])
            if isinstance(e, list) and len(e) == 2 and isinstance(e[1], (int, float)) and e[1] > now - horizon]


# ── config and callers ──────────────────────────────────────────────────────

def caller_settings(name: str) -> Dict[str, str]:
    """A known caller's settings: its defaults, then config.json outside.callers.<name>."""
    out = dict(KNOWN_CALLERS.get(name, {}))
    try:
        with open(config_path(), encoding="utf-8") as f:
            cfg = json.load(f)
        own = ((cfg.get("outside") or {}).get("callers") or {}).get(name) or {}
    except (OSError, ValueError, AttributeError):
        own = {}
    if isinstance(own, dict):
        out.update({k: v for k, v in own.items() if isinstance(v, str)})
    return out


def live_origin(name: str) -> str:
    return caller_settings(name).get("live_origin", "").rstrip("/")


def list_callers() -> List[Dict[str, str]]:
    callers = _read(CALLERS_PATH).get("callers") or {}
    return [{"name": n, "added_at": str(c.get("added_at") or ""), "key_file": str(c.get("key_file") or "")}
            for n, c in sorted(callers.items()) if isinstance(c, dict)]


def _write_key_file(path: str, key: str) -> None:
    folder = os.path.dirname(path)
    os.makedirs(folder, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=".codec-caller-", suffix=".tmp")   # 0600 from creation
    try:
        with os.fdopen(fd, "w") as f:
            f.write(key + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def add_caller(name: str) -> str:
    """Make a new key for a known caller, write it once to the file the caller reads (0600)
    and keep only its hash. Adding again replaces the key. Returns the key file's path."""
    if name not in known_callers():
        raise Refused("invalid", "unknown caller")
    path = os.path.expanduser(caller_settings(name).get("key_file", ""))
    if not os.path.isabs(path) or os.path.islink(path):
        raise Refused("invalid", "the key file must be an absolute path that is not a link")
    key = secrets.token_hex(32)
    _write_key_file(path, key)
    with codec_jsonstore.file_lock(CALLERS_PATH):
        data = _read(CALLERS_PATH)
        callers = data.get("callers") if isinstance(data.get("callers"), dict) else {}
        callers[name] = {"sha256": hashlib.sha256(key.encode()).hexdigest(),
                         "added_at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"), "key_file": path}
        data["callers"] = callers
        _write(CALLERS_PATH, data)
    _audit("outside_caller_added", {"caller": name})
    return path


def remove_caller(name: str) -> bool:
    with codec_jsonstore.file_lock(CALLERS_PATH):
        data = _read(CALLERS_PATH)
        callers = data.get("callers") if isinstance(data.get("callers"), dict) else {}
        had = callers.pop(name, None) is not None
        if had:
            data["callers"] = callers
            _write(CALLERS_PATH, data)
    if had:
        _audit("outside_caller_removed", {"caller": name})
    return had


def caller_for_key(key: str) -> Optional[str]:
    """The caller a key belongs to, compared in constant time; None for any other key."""
    if not isinstance(key, str) or not key.strip():
        return None
    got = hashlib.sha256(key.strip().encode()).hexdigest()
    found = None
    for name, c in (_read(CALLERS_PATH).get("callers") or {}).items():
        want = str((c or {}).get("sha256") or "") if isinstance(c, dict) else ""
        if want and hmac.compare_digest(got, want) and name in KNOWN_CALLERS:
            found = name
    return found


# ── approvals ───────────────────────────────────────────────────────────────

def _check_write(body: dict) -> Tuple[str, str, dict, str]:
    site, action, params, summary = body.get("site"), body.get("action"), body.get("params", {}), body.get("summary")
    if not isinstance(site, str) or not SITE.fullmatch(site):
        raise Refused("invalid", "the site name is not valid")
    if not isinstance(action, str) or not ACTION.fullmatch(action):
        raise Refused("invalid", "the action name is not valid")
    if not isinstance(params, dict) or len(json.dumps(params, ensure_ascii=False)) > MAX_PARAMS:
        raise Refused("invalid", f"the parameters must be an object of at most {MAX_PARAMS} characters")
    if (not isinstance(summary, str) or not summary.strip() or len(summary) > MAX_SUMMARY
            or _ONE_LINE_BAD.search(summary)):
        raise Refused("invalid", f"the sentence must be one line of 1 to {MAX_SUMMARY} characters")
    return site, action, params, summary


def _approvals_swept(data: dict, now: float) -> Dict[str, dict]:
    recs = data.get("approvals") if isinstance(data.get("approvals"), dict) else {}
    return {k: v for k, v in recs.items() if isinstance(v, dict) and float(v.get("expires", 0)) + GRACE_S > now}


def _save_approvals(data: dict, recs: Dict[str, dict]) -> None:
    newest = sorted(recs.items(), key=lambda kv: float(kv[1].get("created", 0)), reverse=True)[:KEEP]
    data["approvals"] = dict(newest)
    _write(APPROVALS_PATH, data)


def request_approval(caller: str, body: dict) -> dict:
    """POST /v1/approvals: record a write the owner must approve. Returns {id, expires, check}."""
    site, action, params, summary = _check_write(body)
    principal = body.get("principal") or "agent"
    if not isinstance(principal, str) or not PRINCIPAL.fullmatch(principal):
        raise Refused("invalid", "the principal is not valid")
    if holds_link(summary) or holds_link(principal):
        raise Refused("invalid", "the sentence and the caller's name must not hold a link, a domain name or a file "
                                 "name with a dot: what he reads must not be something to tap on")
    d = digest(site, action, params, summary)
    now = time.time()
    with codec_jsonstore.file_lock(APPROVALS_PATH):
        data = _read(APPROVALS_PATH)
        asked = _times(data.get("asked"), 3600, now)
        if sum(1 for e in asked if e[0] == caller) >= ASKS_PER_HOUR or len(asked) >= ASKS_PER_HOUR_ALL:
            raise Refused("rate", "too many approval requests this hour; wait before the next one")
        recs = _approvals_swept(data, now)
        aid = secrets.token_hex(16)
        recs[aid] = {"caller": caller, "principal": principal, "site": site, "action": action, "summary": summary,
                     "digest": d, "created": now, "expires": now + APPROVAL_TTL_S, "status": "pending", "used": False}
        data["asked"] = asked + [[caller, now]]
        _save_approvals(data, recs)
    _audit("outside_approval_requested", {"caller": caller, "approval": aid[:8], "check": d[:8],
                                          "site": site, "action": action})
    _push("outside_approval")
    return {"id": aid, "expires": _iso(now + APPROVAL_TTL_S), "check": d[:8]}


def _record(recs: Dict[str, dict], aid: str, caller: Optional[str]) -> dict:
    rec = recs.get(aid) if isinstance(aid, str) and ID.fullmatch(aid) else None
    # An approval belongs to the caller that asked for it; to anyone else it does not exist.
    if rec is None or (caller is not None and rec.get("caller") != caller):
        raise Refused("unknown", "no such approval")
    return rec


def _state(rec: dict, now: float) -> str:
    return "expired" if now >= float(rec.get("expires", 0)) else str(rec.get("status") or "pending")


def approval_status(caller: str, aid: str) -> dict:
    now = time.time()
    with codec_jsonstore.file_lock(APPROVALS_PATH):
        rec = _record(_approvals_swept(_read(APPROVALS_PATH), now), aid, caller)
    return {"status": _state(rec, now), "used": bool(rec.get("used"))}


def _change(aid: str, caller: Optional[str], fn):
    """Run fn(rec, now) on one approval under the lock and save; a Refused it raises after
    marking the record is saved too (a mismatch burns the approval)."""
    now = time.time()
    with codec_jsonstore.file_lock(APPROVALS_PATH):
        data = _read(APPROVALS_PATH)
        recs = _approvals_swept(data, now)
        rec = _record(recs, aid, caller)
        try:
            return fn(rec, now)
        finally:
            _save_approvals(data, recs)


def use_approval(caller: str, aid: str, body: dict) -> dict:
    """POST /v1/approvals/{id}/use: the same write again, once, after the owner approved it."""
    d = digest(*_check_write(body))

    def _use(rec, now):
        if now >= float(rec.get("expires", 0)):
            rec["used"] = True
            raise Refused("expired", "this approval has expired")
        if rec.get("used"):
            raise Refused("used", "this approval was already used or burned")
        if not hmac.compare_digest(d, str(rec.get("digest") or "")):
            rec["used"] = True
            raise Refused("mismatch", "the write differs from the one the owner approved; the approval is burned")
        state = str(rec.get("status") or "pending")
        if state != "approved":
            raise Refused(state, f"the approval is {state}")
        rec["used"] = True
        return {"ok": True, "site": rec.get("site"), "action": rec.get("action")}

    out = _change(aid, caller, _use)
    _audit("outside_approval_used", {"caller": caller, "approval": aid[:8]})
    return out


def burn_approval(caller: str, aid: str) -> dict:
    def _burn(rec, now):
        was = bool(rec.get("used"))
        rec["used"] = True
        return {"burned": not was}
    return _change(aid, caller, _burn)


def pending_approval(aid: str) -> dict:
    """An approval the owner may still decide on (pending, not expired, not used); Refused otherwise."""
    now = time.time()
    with codec_jsonstore.file_lock(APPROVALS_PATH):
        rec = _record(_approvals_swept(_read(APPROVALS_PATH), now), aid, None)
    state = _state(rec, now)
    if rec.get("used"):
        raise Refused("used", "this approval was already used or burned")
    if state != "pending":
        raise Refused(state, f"the approval is {state}")
    return dict(rec, id=aid)


def decide(aid: str, approved: bool, digest_seen: str = "", credential: str = "") -> None:
    """The owner's decision. Approve only when the digest is the one the challenge was bound to."""
    def _decide(rec, now):
        if rec.get("used"):
            raise Refused("used", "this approval was already used or burned")
        state = _state(rec, now)
        if state != "pending":
            raise Refused(state, f"the approval is {state}")
        if approved and not hmac.compare_digest(str(digest_seen), str(rec.get("digest") or "")):
            raise Refused("mismatch", "the approval changed since the challenge")
        rec["status"] = "approved" if approved else "denied"
        rec["decided"] = now
    _change(aid, None, _decide)
    if approved:
        _audit("outside_approval_approved", {"approval": aid[:8], "credential": credential[:16]})
    else:
        _audit("outside_approval_declined", {"approval": aid[:8]})


# ── handoffs ────────────────────────────────────────────────────────────────

def _link_patterns(origin: str):
    o = re.escape(origin)
    return re.compile(o + r"/h/([0-9a-f]{32})\?t=([0-9a-f]{32})"), re.compile(o + r"/h/([0-9a-f]{32})/mac\?t=([0-9a-f]{32})")


def _links(caller: str, links: Any) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """(id, phone, mac) from a notice's links, both pointing at the caller's live view and the same id."""
    if not isinstance(links, dict) or set(links) - {"phone", "mac"}:
        raise Refused("invalid", "links must be {phone, mac}")
    phone, mac = links.get("phone"), links.get("mac")
    if phone is None and mac is None:
        return None, None, None      # the live view did not start: the window is open at the Mac
    origin = live_origin(caller)
    p_re, m_re = _link_patterns(origin)
    p = p_re.fullmatch(phone) if isinstance(phone, str) and origin else None
    m = m_re.fullmatch(mac) if isinstance(mac, str) and origin else None
    if not p or not m or p.group(1) != m.group(1):
        raise Refused("invalid", "the links must point at the live view set for this caller")
    return p.group(1), phone, mac


def link_token(rec: dict, which: str) -> Optional[str]:
    """The one-time token of a stored link, re-checked against the caller's live origin now."""
    origin = live_origin(str(rec.get("caller") or ""))
    link = rec.get(which)
    if not origin or not isinstance(link, str):
        return None
    m = _link_patterns(origin)[0 if which == "phone" else 1].fullmatch(link)
    return m.group(2) if m and m.group(1) == rec.get("id") else None


def _handoffs_swept(data: dict, now: float) -> Dict[str, dict]:
    recs = data.get("handoffs") if isinstance(data.get("handoffs"), dict) else {}
    return {k: v for k, v in recs.items() if isinstance(v, dict) and float(v.get("expires", 0)) + GRACE_S > now}


def _save_handoffs(data: dict, recs: Dict[str, dict]) -> None:
    newest = sorted(recs.items(), key=lambda kv: float(kv[1].get("created", 0)), reverse=True)[:KEEP]
    data["handoffs"] = dict(newest)
    _write(HANDOFFS_PATH, data)


def open_handoff(caller: str, body: dict) -> dict:
    """POST /v1/notify: a wall the owner clears himself. The two links stay in the store, never in a page."""
    site, wall, host = body.get("site"), body.get("wall"), body.get("host")
    if body.get("kind") != "handoff":
        raise Refused("invalid", "the only notice is a handoff")
    if not isinstance(site, str) or not SITE.fullmatch(site):
        raise Refused("invalid", "the site name is not valid")
    if wall not in WALLS:
        raise Refused("invalid", "a handoff is for a captcha, a bot check or a login")
    if not isinstance(host, str) or not HOST.fullmatch(host):
        raise Refused("invalid", "the host is not valid")
    hid, phone, mac = _links(caller, body.get("links"))
    ttl = body.get("expires_in_s", 600)
    if not isinstance(ttl, int) or isinstance(ttl, bool) or not 60 <= ttl <= 900:
        raise Refused("invalid", "expires_in_s must be 60 to 900")
    now = time.time()
    with codec_jsonstore.file_lock(HANDOFFS_PATH):
        data = _read(HANDOFFS_PATH)
        sent = _times(data.get("sent"), 86400, now)
        mine = [e for e in sent if e[0] == caller]
        if sum(1 for e in mine if e[1] > now - 3600) >= NOTICES_PER_HOUR or len(mine) >= NOTICES_PER_DAY:
            raise Refused("rate", "too many handoff notices; wait before the next one")
        recs = _handoffs_swept(data, now)
        if hid in recs:
            raise Refused("invalid", "this handoff was already sent")
        hid = hid or secrets.token_hex(16)
        recs[hid] = {"id": hid, "caller": caller, "site": site, "wall": wall, "host": host, "created": now,
                     "expires": now + ttl, "phone": phone, "mac": mac, "state": "open"}
        data["sent"] = sent + [[caller, now]]
        _save_handoffs(data, recs)
    _audit("outside_handoff_opened", {"caller": caller, "handoff": hid[:8], "site": site, "wall": wall,
                                      "live": phone is not None})
    _push("outside_handoff")
    return {"ok": True, "telegram": True}


def handoff(hid: str) -> Optional[dict]:
    """An open, unexpired handoff, or None."""
    if not isinstance(hid, str) or not ID.fullmatch(hid):
        return None
    now = time.time()
    rec = _handoffs_swept(_read(HANDOFFS_PATH), now).get(hid)
    if not rec or rec.get("state") not in ("open", "phone") or now >= float(rec.get("expires", 0)):
        return None
    return rec


def set_handoff_state(hid: str, state: str, how: str = "") -> bool:
    """Move a handoff to `phone` (the live view was opened) or `closed` (with how). False when it was not open."""
    now = time.time()
    with codec_jsonstore.file_lock(HANDOFFS_PATH):
        data = _read(HANDOFFS_PATH)
        recs = _handoffs_swept(data, now)
        rec = recs.get(hid)
        if not rec or rec.get("state") == "closed":
            return False
        rec["state"] = state
        if state == "closed":
            rec["how"] = how
            rec["phone"] = rec["mac"] = None       # a used or dead link is never kept
        _save_handoffs(data, recs)
    if state == "closed":
        _audit("outside_handoff_closed", {"handoff": hid[:8], "how": how})
    return True


# ── mail ────────────────────────────────────────────────────────────────────

def _send_gmail(to: str, subject: str, text: str) -> None:
    """Through the Gmail skill's own service helper; refused when the skill is switched off."""
    import base64
    from email.mime.text import MIMEText

    import codec_dispatch
    mod = codec_dispatch.feature_module("google_gmail")
    if mod is None:
        raise Refused("refused", "the Gmail skill is switched off")
    msg = MIMEText(text, "plain", "utf-8")
    msg["to"] = to
    msg["subject"] = subject
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
    mod._get_service().users().messages().send(userId="me", body={"raw": raw}).execute()


def send_mail(caller: str, body: dict) -> dict:
    """POST /v1/mail: plain text to the one address set for this caller, MAIL_PER_DAY a day.
    Blocking (a Gmail call): routes run it in a worker thread."""
    subject, text = body.get("subject"), body.get("text")
    if not isinstance(subject, str) or not subject.strip() or len(subject) > MAX_SUBJECT or _ONE_LINE_BAD.search(subject):
        raise Refused("invalid", f"the subject must be one line of 1 to {MAX_SUBJECT} characters")
    if not isinstance(text, str) or len(text) > MAX_TEXT:      # empty is fine, as Gate's fake broker takes it
        raise Refused("invalid", f"the text must be at most {MAX_TEXT} characters")
    to = caller_settings(caller).get("mail_to", "").strip()
    if not _EMAIL.fullmatch(to):
        raise Refused("refused", "no mail address is set for this caller")
    now = time.time()
    with codec_jsonstore.file_lock(CALLERS_PATH):
        data = _read(CALLERS_PATH)
        sent = _times(data.get("mail"), 86400, now)
        if sum(1 for e in sent if e[0] == caller) >= MAIL_PER_DAY:
            raise Refused("rate", "too many mails today")
        data["mail"] = sent + [[caller, now]]      # reserved before the send, given back if it fails
        _write(CALLERS_PATH, data)
    try:
        _send_gmail(to, subject, text)
    except Exception as e:
        with codec_jsonstore.file_lock(CALLERS_PATH):
            data = _read(CALLERS_PATH)
            data["mail"] = [x for x in _times(data.get("mail"), 86400, time.time()) if x != [caller, now]]
            _write(CALLERS_PATH, data)
        if isinstance(e, Refused):
            raise
        raise Refused("unavailable", "the mail was not sent") from None
    _audit("outside_mail_sent", {"caller": caller, "subject_chars": len(subject), "text_chars": len(text)})
    return {"ok": True}


# ── Inbox ───────────────────────────────────────────────────────────────────

def inbox_items() -> List[dict]:
    """The two needs-you kinds for GET /api/inbox. Never a link or a token."""
    if not enabled():
        return []
    now = time.time()
    items = []
    for aid, r in _approvals_swept(_read(APPROVALS_PATH), now).items():
        if r.get("used") or _state(r, now) != "pending":
            continue
        caller = str(r.get("caller") or "")
        items.append({
            "id": f"outside_approval_{aid}", "kind": "outside_approval", "group": "needs_you", "read": False,
            "approval_id": aid, "caller": caller, "site": r.get("site"), "action": r.get("action"),
            "asked_by": r.get("principal"), "title": f"{caller} wants to: {r.get('summary')}",
            "body": str(r.get("summary") or ""),
            "created": datetime.fromtimestamp(float(r.get("created", 0))).strftime("%Y-%m-%dT%H:%M:%S"),
            "at": float(r.get("created", 0)), "expires_in": max(0, int(float(r["expires"]) - now)),
        })
    for hid, h in _handoffs_swept(_read(HANDOFFS_PATH), now).items():
        if h.get("state") not in ("open", "phone") or now >= float(h.get("expires", 0)):
            continue
        items.append({
            "id": f"outside_handoff_{hid}", "kind": "outside_handoff", "group": "needs_you", "read": False,
            "handoff_id": hid, "caller": str(h.get("caller") or ""), "site": h.get("site"), "wall": h.get("wall"),
            "title": f"{h.get('site')} needs you: {h.get('wall')}",
            "created": datetime.fromtimestamp(float(h.get("created", 0))).strftime("%Y-%m-%dT%H:%M:%S"),
            "at": float(h.get("created", 0)), "expires_in": max(0, int(float(h["expires"]) - now)),
            "live": h.get("phone") is not None or h.get("state") == "phone",
        })
    return items
