"""CODEC Memory Upgrade — identity boot payload, temporal facts, CCF compression.

  L0/L1  identity.txt     →  always-loaded boot payload (<200 tok)

  facts  table            →  temporal key/value store with
                             valid_from / valid_until / superseded_by

  CCF    rule-based       →  entity abbreviation + filler stripping
                             for memory writes that need shrinking

Conversation recall (recent sessions, FTS5 search over full history) lives
in codec_memory.CodecMemory: get_sessions() and search().
"""
from __future__ import annotations
import json
import os
import re
import sqlite3
import logging
from datetime import datetime
from typing import Optional

log = logging.getLogger("codec_memory_upgrade")

from codec_config import DB_PATH

MEMORY_DIR      = os.path.expanduser("~/.codec/memory")
IDENTITY_PATH   = os.path.join(MEMORY_DIR, "identity.txt")
ENTITY_MAP_PATH = os.path.join(MEMORY_DIR, "entity_map.json")

os.makedirs(MEMORY_DIR, exist_ok=True)


# ─────────────────────────────────────────────────────────────────────────────
# Phase 1 — Tiered Boot Loader
# ─────────────────────────────────────────────────────────────────────────────

def load_identity() -> str:
    """Return L0+L1 identity.txt contents, empty string if missing."""
    try:
        with open(IDENTITY_PATH, encoding="utf-8") as f:
            return f.read().strip()
    except FileNotFoundError:
        return ""


# ─────────────────────────────────────────────────────────────────────────────
# Phase 2 — Temporal Fact Tracking (separate `facts` table, non-destructive)
# ─────────────────────────────────────────────────────────────────────────────

_FACTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS facts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    fact_type TEXT DEFAULT 'generic',
    confidence REAL DEFAULT 1.0,
    valid_from TEXT NOT NULL,
    valid_until TEXT,
    superseded_by INTEGER,
    user_id TEXT DEFAULT 'default',
    source TEXT
);
CREATE INDEX IF NOT EXISTS idx_facts_key ON facts(key);
CREATE INDEX IF NOT EXISTS idx_facts_valid ON facts(valid_until);
CREATE INDEX IF NOT EXISTS idx_facts_user ON facts(user_id);
"""


def _conn() -> sqlite3.Connection:
    # A9 / SR-12: 5s busy_timeout so concurrent chat + observer + facts
    # writes wait instead of raising SQLITE_BUSY immediately. WAL is per-DB
    # (already enabled by codec_memory's first writer); applying it here is
    # idempotent.
    c = sqlite3.connect(DB_PATH, timeout=5.0)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA busy_timeout=5000")
    c.executescript(_FACTS_SCHEMA)
    return c


def store_fact(key: str, value: str, fact_type: str = "generic",
               confidence: float = 1.0, user_id: str = "default",
               source: str = "", supersede: bool = True) -> int:
    """Store a fact. If supersede=True and an active fact with same key exists,
    mark it valid_until=now and link superseded_by → new row."""
    now = datetime.now().isoformat()
    c = _conn()
    try:
        new_id = c.execute(
            "INSERT INTO facts (key,value,fact_type,confidence,valid_from,user_id,source) "
            "VALUES (?,?,?,?,?,?,?)",
            (key, value, fact_type, confidence, now, user_id, source),
        ).lastrowid
        if supersede:
            c.execute(
                "UPDATE facts SET valid_until=?, superseded_by=? "
                "WHERE key=? AND user_id=? AND valid_until IS NULL AND id!=?",
                (now, new_id, key, user_id, new_id),
            )
        c.commit()
        return new_id
    finally:
        c.close()


def _origin_filter(origins) -> tuple[str, list]:
    """SQL condition keeping facts whose source reads as one of `origins` (codec_fence.fact_origin,
    P-037). Unknown sources read as untrusted, so with untrusted wanted the other origins' sources
    are left out instead of the wanted ones listed."""
    import codec_fence
    want = {o for o in origins if o in codec_fence.ORIGINS}
    if codec_fence.UNTRUSTED in want:
        other = codec_fence.sources_of(set(codec_fence.ORIGINS) - want)
        return ((f" AND COALESCE(source,'') NOT IN ({','.join('?' * len(other))})", list(other))
                if other else ("", []))
    keep = codec_fence.sources_of(want)
    if not keep:
        return " AND 0", []
    return f" AND COALESCE(source,'') IN ({','.join('?' * len(keep))})", list(keep)


def query_valid_facts(key: Optional[str] = None, user_id: str = "default",
                      limit: int = 50, exclude_sources=(), origins=None) -> list[dict]:
    """Facts currently active (valid_until IS NULL). `exclude_sources` leaves out facts whose
    source tag is one of these (P-026: Deep Chat leaves out the daybreak threads); a missing
    source counts as "". `origins` (P-037) keeps only facts whose source reads as one of these
    origins (codec_fence.fact_origin); None keeps every origin. The defaults leave nothing out."""
    ex = [str(s) for s in (exclude_sources or ())]
    not_in = f" AND COALESCE(source,'') NOT IN ({','.join('?' * len(ex))})" if ex else ""
    if origins is not None:
        cond, keep = _origin_filter(origins)
        not_in += cond
        ex += keep
    c = _conn()
    try:
        if key:
            rows = c.execute(
                "SELECT id,key,value,fact_type,confidence,valid_from,source "
                "FROM facts WHERE key=? AND user_id=? AND valid_until IS NULL" + not_in + " "
                "ORDER BY id DESC LIMIT ?",
                (key, user_id, *ex, limit),
            ).fetchall()
        else:
            rows = c.execute(
                "SELECT id,key,value,fact_type,confidence,valid_from,source "
                "FROM facts WHERE user_id=? AND valid_until IS NULL" + not_in + " "
                "ORDER BY id DESC LIMIT ?",
                (user_id, *ex, limit),
            ).fetchall()
        cols = ["id", "key", "value", "fact_type", "confidence", "valid_from", "source"]
        return [dict(zip(cols, r)) for r in rows]
    finally:
        c.close()


def expire_fact(key: str, user_id: str = "default") -> int:
    """Close an active fact without replacing it (Daybreak thread close).
    Sets valid_until=now; superseded_by stays NULL (closed, not superseded).
    Returns the number of rows expired."""
    now = datetime.now().isoformat()
    c = _conn()
    try:
        cur = c.execute(
            "UPDATE facts SET valid_until=? "
            "WHERE key=? AND user_id=? AND valid_until IS NULL",
            (now, key, user_id),
        )
        c.commit()
        return cur.rowcount
    finally:
        c.close()


def get_fact_history(key: str, user_id: str = "default") -> list[dict]:
    """Full timeline for a key — all versions, newest first."""
    c = _conn()
    try:
        rows = c.execute(
            "SELECT id,value,valid_from,valid_until,superseded_by,confidence,source "
            "FROM facts WHERE key=? AND user_id=? ORDER BY id DESC",
            (key, user_id),
        ).fetchall()
        cols = ["id", "value", "valid_from", "valid_until", "superseded_by", "confidence", "source"]
        return [dict(zip(cols, r)) for r in rows]
    finally:
        c.close()


def find_contradictions(user_id: str = "default") -> list[dict]:
    """Keys with >1 version still marked valid (shouldn't happen, audit tool)."""
    c = _conn()
    try:
        rows = c.execute(
            "SELECT key, COUNT(*) as n FROM facts "
            "WHERE user_id=? AND valid_until IS NULL GROUP BY key HAVING n>1",
            (user_id,),
        ).fetchall()
        return [{"key": r[0], "active_versions": r[1]} for r in rows]
    finally:
        c.close()


# ─────────────────────────────────────────────────────────────────────────────
# Phase 3 — CCF (CODEC Compressed Format) rule-based compressor
# ─────────────────────────────────────────────────────────────────────────────

# Default entity map ships only generic abbreviations. Personal abbreviations
# (user's name, address, employer, location) are NOT shipped — they get added
# at runtime by the user via the dashboard's settings panel and persisted
# locally to ~/.codec/entity_map.json.
DEFAULT_ENTITY_MAP = {
    "Claude Desktop": "CD",
    "Claude Code": "CC",
    "Claude Cursor": "CCur",
    "Mac Studio": "MS",
    "localhost:8081": "L81",
    "localhost:8082": "L82",
    "localhost:8083": "L83",
    "localhost:8084": "L84",
    "localhost:8085": "L85",
}

FILLER_WORDS = {
    "basically", "actually", "literally", "honestly", "sort of", "kind of",
    "you know", "i mean", "like,", "um ", "uh ", "er ",
}


def _load_entity_map() -> dict:
    if os.path.exists(ENTITY_MAP_PATH):
        try:
            with open(ENTITY_MAP_PATH, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return DEFAULT_ENTITY_MAP.copy()


def _entity_map_for_edit() -> dict:
    """The map as it is on disk. Raises when the file cannot be read, so a typo made by hand
    never ends with the defaults written over the owner's list."""
    if not os.path.exists(ENTITY_MAP_PATH):
        return DEFAULT_ENTITY_MAP.copy()
    with open(ENTITY_MAP_PATH, encoding="utf-8") as f:
        return json.load(f)


def _save_entity_map(m: dict) -> None:
    # Fix #9 Phase 1: atomic write (sort_keys preserved for stable diffs).
    import codec_jsonstore
    codec_jsonstore.atomic_write_json(ENTITY_MAP_PATH, m, sort_keys=True)


def compress_rule_based(text: str, entity_map: Optional[dict] = None) -> str:
    """Apply entity substitutions + filler removal. Preserves FTS-friendly tokens."""
    if not text:
        return text
    emap = entity_map or _load_entity_map()
    out = text
    # Sort by length desc so longer phrases match first (e.g., "Acme Inc" before "Acme")
    for full, abbr in sorted(emap.items(), key=lambda kv: -len(kv[0])):
        out = re.sub(r'\b' + re.escape(full) + r'\b', abbr, out, flags=re.IGNORECASE)
    for f in FILLER_WORDS:
        out = re.sub(r'\b' + re.escape(f) + r'\b', '', out, flags=re.IGNORECASE)
    out = re.sub(r'\s+', ' ', out).strip()
    return out


def decompress_for_display(text: str, entity_map: Optional[dict] = None) -> str:
    """Expand abbreviations back for human readability."""
    if not text:
        return text
    emap = entity_map or _load_entity_map()
    out = text
    for full, abbr in sorted(emap.items(), key=lambda kv: -len(kv[1])):
        out = re.sub(r'\b' + re.escape(abbr) + r'\b', full, out)
    return out


def add_entity(full: str, abbr: str) -> dict:
    m = _entity_map_for_edit()
    m[full] = abbr
    _save_entity_map(m)
    return m


def remove_entity(full: str) -> dict:
    m = _entity_map_for_edit()
    m.pop(full, None)
    _save_entity_map(m)
    return m


def list_entities() -> dict:
    return _load_entity_map()


# Seed default entity map file on first import
if not os.path.exists(ENTITY_MAP_PATH):
    _save_entity_map(DEFAULT_ENTITY_MAP)
