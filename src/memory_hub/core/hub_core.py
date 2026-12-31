#!/usr/bin/env python3
"""Core constants, SQLite schema and small shared helpers for the Memory Hub."""
import hashlib
import json
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from memory_hub import hub_config

BASE_DIR = hub_config.BASE_DIR
DEFAULT_HOT_DB = hub_config.DB_PATH
DEFAULT_DB = DEFAULT_HOT_DB
DEFAULT_CONFIG = hub_config.DEFAULT_CONFIG
LOCAL_TZ = timezone(timedelta(hours=hub_config.TZ_OFFSET_HOURS))

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    external_id TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    url TEXT DEFAULT '',
    created_at REAL,
    updated_at REAL,
    msg_count INTEGER NOT NULL DEFAULT 0,
    char_count INTEGER NOT NULL DEFAULT 0,
    content_hash TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_conv_source_upd ON conversations(source, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_conv_upd ON conversations(updated_at DESC);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    external_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    role TEXT NOT NULL,
    created_at REAL,
    body TEXT NOT NULL,
    is_noise INTEGER NOT NULL DEFAULT 0,
    noise_kind TEXT NOT NULL DEFAULT '',
    UNIQUE(conversation_id, external_id)
);
CREATE INDEX IF NOT EXISTS idx_msg_conv_seq ON messages(conversation_id, seq);
CREATE INDEX IF NOT EXISTS idx_msg_created ON messages(created_at DESC);

CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    body, content='messages', content_rowid='id', tokenize='trigram'
);
CREATE TRIGGER IF NOT EXISTS trig_msg_ai AFTER INSERT ON messages BEGIN
    INSERT INTO messages_fts(rowid, body) VALUES (new.id, new.body);
END;
CREATE TRIGGER IF NOT EXISTS trig_msg_ad AFTER DELETE ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, body) VALUES ('delete', old.id, old.body);
END;
CREATE TRIGGER IF NOT EXISTS trig_msg_au AFTER UPDATE OF body ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, body) VALUES ('delete', old.id, old.body);
    INSERT INTO messages_fts(rowid, body) VALUES (new.id, new.body);
END;

CREATE TABLE IF NOT EXISTS event_index (
    id INTEGER PRIMARY KEY,
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    event_time TEXT,
    event TEXT NOT NULL,
    entities TEXT DEFAULT '',
    status TEXT DEFAULT '',
    source TEXT DEFAULT '',
    quote TEXT DEFAULT '',
    row_ids TEXT DEFAULT '',
    confidence TEXT DEFAULT '',
    model TEXT DEFAULT '',
    created_at REAL,
    kind TEXT DEFAULT '',
    stated_at REAL,
    event_ts REAL,
    event_uid TEXT NOT NULL DEFAULT '',
    lifecycle TEXT NOT NULL DEFAULT 'active',
    superseded_by TEXT NOT NULL DEFAULT '',
    superseded_at REAL
);
CREATE VIRTUAL TABLE IF NOT EXISTS event_fts USING fts5(
    event, entities, status, quote, content='event_index', content_rowid='id', tokenize='trigram'
);
CREATE TRIGGER IF NOT EXISTS trig_ev_ai AFTER INSERT ON event_index BEGIN
    INSERT INTO event_fts(rowid, event, entities, status, quote) VALUES (new.id, new.event, new.entities, new.status, new.quote);
END;
CREATE TRIGGER IF NOT EXISTS trig_ev_ad AFTER DELETE ON event_index BEGIN
    INSERT INTO event_fts(event_fts, rowid, event, entities, status, quote) VALUES ('delete', old.id, old.event, old.entities, old.status, old.quote);
END;
CREATE TRIGGER IF NOT EXISTS trig_ev_au AFTER UPDATE ON event_index BEGIN
    INSERT INTO event_fts(event_fts, rowid, event, entities, status, quote) VALUES ('delete', old.id, old.event, old.entities, old.status, old.quote);
    INSERT INTO event_fts(rowid, event, entities, status, quote) VALUES (new.id, new.event, new.entities, new.status, new.quote);
END;

CREATE TABLE IF NOT EXISTS l2_digests (
    conversation_id TEXT PRIMARY KEY REFERENCES conversations(id) ON DELETE CASCADE,
    source TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    decisions TEXT NOT NULL DEFAULT '',
    entities TEXT NOT NULL DEFAULT '',
    tags TEXT NOT NULL DEFAULT '',
    updated_at REAL,
    source_hash TEXT NOT NULL DEFAULT '',
    distill_mode TEXT NOT NULL DEFAULT 'rule',
    model TEXT NOT NULL DEFAULT '',
    quotes TEXT DEFAULT '[]',
    prompt_version TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_l2_upd ON l2_digests(updated_at DESC);

CREATE VIRTUAL TABLE IF NOT EXISTS l2_fts USING fts5(
    title, summary, decisions, entities, tags,
    content='l2_digests', content_rowid='rowid', tokenize='trigram'
);
CREATE TRIGGER IF NOT EXISTS trig_l2_ai AFTER INSERT ON l2_digests BEGIN
    INSERT INTO l2_fts(rowid, title, summary, decisions, entities, tags)
    VALUES (new.rowid, new.title, new.summary, new.decisions, new.entities, new.tags);
END;
CREATE TRIGGER IF NOT EXISTS trig_l2_ad AFTER DELETE ON l2_digests BEGIN
    INSERT INTO l2_fts(l2_fts, rowid, title, summary, decisions, entities, tags)
    VALUES ('delete', old.rowid, old.title, old.summary, old.decisions, old.entities, old.tags);
END;
CREATE TRIGGER IF NOT EXISTS trig_l2_au AFTER UPDATE ON l2_digests BEGIN
    INSERT INTO l2_fts(l2_fts, rowid, title, summary, decisions, entities, tags)
    VALUES ('delete', old.rowid, old.title, old.summary, old.decisions, old.entities, old.tags);
    INSERT INTO l2_fts(rowid, title, summary, decisions, entities, tags)
    VALUES (new.rowid, new.title, new.summary, new.decisions, new.entities, new.tags);
END;

CREATE TABLE IF NOT EXISTS l1_topics (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'general',
    summary TEXT NOT NULL DEFAULT '',
    key_facts TEXT NOT NULL DEFAULT '',
    source_conv_ids TEXT NOT NULL DEFAULT '[]',
    updated_at REAL NOT NULL
);

CREATE VIRTUAL TABLE IF NOT EXISTS l1_fts USING fts5(
    title, category, summary, key_facts,
    content='l1_topics', content_rowid='rowid', tokenize='trigram'
);
CREATE TRIGGER IF NOT EXISTS trig_l1_ai AFTER INSERT ON l1_topics BEGIN
    INSERT INTO l1_fts(rowid, title, category, summary, key_facts)
    VALUES (new.rowid, new.title, new.category, new.summary, new.key_facts);
END;
CREATE TRIGGER IF NOT EXISTS trig_l1_ad AFTER DELETE ON l1_topics BEGIN
    INSERT INTO l1_fts(l1_fts, rowid, title, category, summary, key_facts)
    VALUES ('delete', old.rowid, old.title, old.category, old.summary, old.key_facts);
END;
CREATE TRIGGER IF NOT EXISTS trig_l1_au AFTER UPDATE ON l1_topics BEGIN
    INSERT INTO l1_fts(l1_fts, rowid, title, category, summary, key_facts)
    VALUES ('delete', old.rowid, old.title, old.category, old.summary, old.key_facts);
    INSERT INTO l1_fts(rowid, title, category, summary, key_facts)
    VALUES (new.rowid, new.title, new.category, new.summary, new.key_facts);
END;

CREATE TABLE IF NOT EXISTS l0_profile (
    key TEXT PRIMARY KEY,
    category TEXT NOT NULL DEFAULT 'profile',
    content TEXT NOT NULL,
    updated_at REAL NOT NULL,
    source TEXT NOT NULL DEFAULT 'manual'
);
CREATE TABLE IF NOT EXISTS retrieval_feedback (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at REAL NOT NULL,
    query TEXT NOT NULL,
    qnorm TEXT NOT NULL,
    tool TEXT NOT NULL DEFAULT '',
    verdict TEXT NOT NULL,
    target_type TEXT NOT NULL DEFAULT 'query',
    target_id TEXT NOT NULL DEFAULT '',
    target_event_id INTEGER,
    target_conversation_id TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    corrected_fact TEXT NOT NULL DEFAULT '',
    active INTEGER NOT NULL DEFAULT 1,
    source TEXT NOT NULL DEFAULT 'mcp'
);
CREATE INDEX IF NOT EXISTS idx_feedback_qnorm ON retrieval_feedback(qnorm, active);
CREATE INDEX IF NOT EXISTS idx_feedback_target ON retrieval_feedback(target_type, target_id, active);

CREATE TABLE IF NOT EXISTS l0_profile_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL,
    version INTEGER NOT NULL,
    category TEXT NOT NULL DEFAULT 'profile',
    content TEXT NOT NULL,
    updated_at REAL NOT NULL,
    source TEXT NOT NULL DEFAULT 'manual',
    change_reason TEXT NOT NULL DEFAULT '',
    change_type TEXT NOT NULL DEFAULT '',
    evidence TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    UNIQUE(key, version)
);
CREATE INDEX IF NOT EXISTS idx_l0_hist_key ON l0_profile_history(key, version DESC);

CREATE TABLE IF NOT EXISTS memory_states (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    domain TEXT NOT NULL,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    stability TEXT NOT NULL DEFAULT 'evolving',
    confidence TEXT NOT NULL DEFAULT 'medium',
    stated_at REAL NOT NULL,
    effective_from REAL NOT NULL,
    valid_to REAL,
    source TEXT NOT NULL DEFAULT 'manual',
    source_conv_id TEXT NOT NULL DEFAULT '',
    source_row_id INTEGER,
    source_event_id INTEGER,
    source_event_uid TEXT NOT NULL DEFAULT '',
    quote TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_states_current ON memory_states(domain, key, valid_to, effective_from DESC);
CREATE INDEX IF NOT EXISTS idx_states_effective ON memory_states(domain, key, effective_from DESC);

CREATE TABLE IF NOT EXISTS memory_nodes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    parent_id INTEGER,
    level INTEGER NOT NULL,
    kind TEXT NOT NULL,
    domain TEXT NOT NULL DEFAULT 'other',
    month TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    key_facts TEXT NOT NULL DEFAULT '',
    source_conv_id TEXT NOT NULL DEFAULT '',
    source_seq_start INTEGER NOT NULL DEFAULT -1,
    source_seq_end INTEGER NOT NULL DEFAULT -1,
    source_row_start INTEGER,
    source_row_end INTEGER,
    time_start REAL,
    time_end REAL,
    child_count INTEGER NOT NULL DEFAULT 0,
    char_count INTEGER NOT NULL DEFAULT 0,
    source_hash TEXT NOT NULL DEFAULT '',
    summary_mode TEXT NOT NULL DEFAULT 'extractive',
    status TEXT NOT NULL DEFAULT 'ready',
    version INTEGER NOT NULL DEFAULT 1,
    generated_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(kind, domain, month, source_conv_id, source_seq_start, source_seq_end)
);
CREATE INDEX IF NOT EXISTS idx_nodes_parent ON memory_nodes(parent_id);
CREATE INDEX IF NOT EXISTS idx_nodes_level ON memory_nodes(level, domain, month);
CREATE INDEX IF NOT EXISTS idx_nodes_conv ON memory_nodes(source_conv_id);

CREATE VIRTUAL TABLE IF NOT EXISTS memory_nodes_fts USING fts5(
    title, summary, key_facts, content='memory_nodes', content_rowid='id', tokenize='trigram'
);
CREATE TRIGGER IF NOT EXISTS trig_node_ai AFTER INSERT ON memory_nodes BEGIN
    INSERT INTO memory_nodes_fts(rowid, title, summary, key_facts)
    VALUES (new.id, new.title, new.summary, new.key_facts);
END;
CREATE TRIGGER IF NOT EXISTS trig_node_ad AFTER DELETE ON memory_nodes BEGIN
    INSERT INTO memory_nodes_fts(memory_nodes_fts, rowid, title, summary, key_facts)
    VALUES ('delete', old.id, old.title, old.summary, old.key_facts);
END;
CREATE TRIGGER IF NOT EXISTS trig_node_au AFTER UPDATE OF title, summary, key_facts ON memory_nodes BEGIN
    INSERT INTO memory_nodes_fts(memory_nodes_fts, rowid, title, summary, key_facts)
    VALUES ('delete', old.id, old.title, old.summary, old.key_facts);
    INSERT INTO memory_nodes_fts(rowid, title, summary, key_facts)
    VALUES (new.id, new.title, new.summary, new.key_facts);
END;

CREATE TABLE IF NOT EXISTS sync_cursors (
    source TEXT PRIMARY KEY,
    cursor_val TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL
);
"""


def open_db(db_path: Path = DEFAULT_DB) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.executescript(SCHEMA)
    return conn


def ensure_l0_history(db: sqlite3.Connection, commit: bool = True) -> None:
    """Create the L0 version table and backfill one baseline version per existing key."""
    db.execute("""CREATE TABLE IF NOT EXISTS l0_profile_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        key TEXT NOT NULL,
        version INTEGER NOT NULL,
        category TEXT NOT NULL DEFAULT 'profile',
        content TEXT NOT NULL,
        updated_at REAL NOT NULL,
        source TEXT NOT NULL DEFAULT 'manual',
        change_reason TEXT NOT NULL DEFAULT '',
        change_type TEXT NOT NULL DEFAULT '',
        evidence TEXT NOT NULL DEFAULT '',
        created_at REAL NOT NULL,
        UNIQUE(key, version)
    )""")
    db.execute("CREATE INDEX IF NOT EXISTS idx_l0_hist_key ON l0_profile_history(key, version DESC)")
    now = time.time()
    rows = db.execute("SELECT key, category, content, updated_at, source FROM l0_profile").fetchall()
    for r in rows:
        key, cat, content, upd, src = r[0], r[1], r[2], r[3], r[4]
        have = db.execute("SELECT 1 FROM l0_profile_history WHERE key=? LIMIT 1", (key,)).fetchone()
        if not have:
            db.execute(
                "INSERT INTO l0_profile_history(key,version,category,content,updated_at,source,"
                "change_reason,change_type,evidence,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (key, 1, cat, content, upd, src,
                 "初始版本（开启 L0 版本记录时的既有内容）", "baseline", "", now),
            )
    if commit:
        db.commit()


def l0_latest_version(db: sqlite3.Connection, key: str, commit: bool = True) -> int:
    ensure_l0_history(db, commit=commit)
    r = db.execute("SELECT MAX(version) FROM l0_profile_history WHERE key=?", (key,)).fetchone()
    return int(r[0] or 0)


def save_l0_profile(db: sqlite3.Connection, key: str, content: str, *,
                    category: str = "profile", source: str = "manual",
                    change_reason: str = "", change_type: str = "",
                    evidence: str = "", updated_at: float | None = None,
                    commit: bool = True) -> dict:
    """Write an L0 entry and append a version row with its factual change reason.

    A write with identical content is a no-op (no duplicate version).
    """
    key = str(key).strip()
    content = (content or "").strip()
    if not key or not content:
        raise ValueError("L0 key and content are required")
    ensure_l0_history(db, commit=commit)
    old = db.execute("SELECT category, content, updated_at, source FROM l0_profile WHERE key=?", (key,)).fetchone()
    ver = l0_latest_version(db, key, commit=commit)
    if old:
        old_cat = old["category"] if hasattr(old, "keys") else old[0]
        old_content = old["content"] if hasattr(old, "keys") else old[1]
        if old_content == content and old_cat == category:
            return {"key": key, "version": ver, "changed": False}
    now = time.time()
    upd = updated_at if updated_at is not None else now
    new_ver = ver + 1
    db.execute(
        """INSERT INTO l0_profile(key, category, content, updated_at, source)
           VALUES (?, ?, ?, ?, ?)
           ON CONFLICT(key) DO UPDATE SET category=excluded.category, content=excluded.content,
             updated_at=excluded.updated_at, source=excluded.source""",
        (key, category, content, upd, source),
    )
    db.execute(
        """INSERT INTO l0_profile_history(key, version, category, content, updated_at, source,
             change_reason, change_type, evidence, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (key, new_ver, category, content, upd, source,
         (change_reason or "内容更新")[:2000], (change_type or "update")[:40],
         (evidence or "")[:8000], now),
    )
    if commit:
        db.commit()
    return {"key": key, "version": new_ver, "changed": True}


def norm_ts(val) -> float | None:
    if val is None or val == "":
        return None
    try:
        v = float(val)
    except (TypeError, ValueError):
        return None
    # Convert milliseconds to seconds
    if v > 1e12:
        v /= 1000.0
    if v <= 0:
        return None
    return v


def fmt_ts(ts: float | None) -> str:
    if not ts:
        return "unknown"
    try:
        return datetime.fromtimestamp(ts, LOCAL_TZ).strftime("%Y-%m-%d %H:%M")
    except (OSError, ValueError, OverflowError):
        return "unknown"


def clean_text(text: str, max_len: int = 20000) -> str:
    if not text:
        return ""
    text = text.replace("\r\n", "\n").strip()
    if len(text) > max_len:
        text = text[:max_len] + "\n...[truncated]"
    return text


def hash_messages(msgs: list[tuple]) -> str:
    h = hashlib.sha256()
    for m in msgs:
        h.update(f"{m[0]}|{m[2]}|{len(m[4])}|{m[4][:120]}".encode("utf-8", errors="ignore"))
    return h.hexdigest()[:16]
