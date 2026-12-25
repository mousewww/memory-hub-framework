#!/usr/bin/env python3
"""Compact hot-DB export and layer statistics."""
from contextlib import closing
import sqlite3
from pathlib import Path

from memory_hub.core.hub_core import DEFAULT_HOT_DB, fmt_ts, open_db

# -------------------- Export Compact Hot DB for Cloud --------------------

def export_hot_db(db: sqlite3.Connection, hot_path: Path = DEFAULT_HOT_DB, max_raw_convs: int = 120, max_msg_chars: int = 800) -> dict:
    """Create a tiny cloud-friendly SQLite DB: full L0/L1/L2 + pruned recent L3."""
    if hot_path.exists():
        hot_path.unlink()
    with closing(open_db(hot_path)) as hot:
        # Copy L0 (current + version history)
        for r in db.execute("SELECT key, category, content, updated_at, source FROM l0_profile"):
            hot.execute("INSERT INTO l0_profile VALUES (?, ?, ?, ?, ?)", tuple(r))
        try:
            for r in db.execute(
                "SELECT key, version, category, content, updated_at, source, change_reason, change_type, evidence, created_at "
                "FROM l0_profile_history"
            ):
                hot.execute(
                    "INSERT INTO l0_profile_history(key,version,category,content,updated_at,source,change_reason,change_type,evidence,created_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)", tuple(r)
                )
        except sqlite3.Error:
            pass
        # Copy L1
        for r in db.execute("SELECT id, title, category, summary, key_facts, source_conv_ids, updated_at FROM l1_topics"):
            hot.execute("INSERT INTO l1_topics VALUES (?, ?, ?, ?, ?, ?, ?)", tuple(r))
        # Copy all conversations metadata + L2 digests
        for r in db.execute("SELECT id, source, external_id, title, url, created_at, updated_at, msg_count, char_count, content_hash FROM conversations"):
            hot.execute("INSERT INTO conversations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", tuple(r))
        for r in db.execute(
            "SELECT conversation_id, source, title, summary, decisions, entities, tags, "
            "updated_at, source_hash, distill_mode, model, quotes FROM l2_digests"):
            hot.execute(
                "INSERT INTO l2_digests(conversation_id, source, title, summary, decisions, "
                "entities, tags, updated_at, source_hash, distill_mode, model, quotes) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", tuple(r))
        # Copy pruned recent L3 messages (capped so cloud stays tiny)
        recent_ids = [
            r["id"]
            for r in db.execute("SELECT id FROM conversations ORDER BY updated_at DESC LIMIT ?", (max_raw_convs,))
        ]
        msg_copied = 0
        for cid in recent_ids:
            for m in db.execute(
                "SELECT conversation_id, external_id, seq, role, created_at, body FROM messages WHERE conversation_id = ? ORDER BY seq",
                (cid,),
            ):
                body = m["body"]
                if len(body) > max_msg_chars:
                    body = body[:max_msg_chars] + "...[truncated on cloud]"
                hot.execute(
                    "INSERT INTO messages (conversation_id, external_id, seq, role, created_at, body) VALUES (?, ?, ?, ?, ?, ?)",
                    (m["conversation_id"], m["external_id"], m["seq"], m["role"], m["created_at"], body),
                )
                msg_copied += 1
        hot.commit()
        hot.execute("VACUUM")
    size_mb = round(hot_path.stat().st_size / (1024 * 1024), 2)
    return {"hot_db": str(hot_path), "size_mb": size_mb, "l3_convs_kept": len(recent_ids), "l3_msgs_kept": msg_copied}


def get_stats(db: sqlite3.Connection, db_path: Path) -> dict:
    by_src = [
        dict(r)
        for r in db.execute(
            "SELECT source, COUNT(*) AS convs, SUM(msg_count) AS msgs FROM conversations GROUP BY source ORDER BY convs DESC"
        )
    ]
    l2_modes = [
        dict(r)
        for r in db.execute("SELECT distill_mode, COUNT(*) AS cnt FROM l2_digests GROUP BY distill_mode")
    ]
    stats = {
        "db_path": str(db_path),
        "size_mb": round(db_path.stat().st_size / (1024 * 1024), 2) if db_path.exists() else 0,
        "l0_entries": db.execute("SELECT COUNT(*) FROM l0_profile").fetchone()[0],
        "l1_topics": db.execute("SELECT COUNT(*) FROM l1_topics").fetchone()[0],
        "l2_digests": db.execute("SELECT COUNT(*) FROM l2_digests").fetchone()[0],
        "l2_modes": l2_modes,
        "l2_stale": db.execute(
            """SELECT COUNT(*) FROM l2_digests d JOIN conversations c ON c.id = d.conversation_id
               WHERE d.source_hash <> c.content_hash"""
        ).fetchone()[0],
        "l3_conversations": db.execute("SELECT COUNT(*) FROM conversations").fetchone()[0],
        "l3_messages": db.execute("SELECT COUNT(*) FROM messages").fetchone()[0],
        "by_source": by_src,
        "latest_message": fmt_ts(db.execute("SELECT MAX(created_at) FROM messages").fetchone()[0]),
        "l0_updated_at": fmt_ts(db.execute(
            "SELECT MAX(updated_at) FROM l0_profile WHERE key = 'core_profile'"
        ).fetchone()[0]),
        "l1_updated_at": fmt_ts(db.execute("SELECT MAX(updated_at) FROM l1_topics").fetchone()[0]),
    }
    table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='hub_versions'").fetchone()
    if table:
        stats["pending_conflicts"] = db.execute(
            "SELECT COUNT(*) FROM hub_versions WHERE review='pending'"
        ).fetchone()[0]
    table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='hub_receipts'").fetchone()
    if table:
        stats["last_ingest_batch"] = fmt_ts(db.execute("SELECT MAX(arrived) FROM hub_receipts").fetchone()[0])
    table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_states'").fetchone()
    if table:
        stats["states_current"] = db.execute(
            "SELECT COUNT(*) FROM memory_states WHERE valid_to IS NULL"
        ).fetchone()[0]
        stats["states_history"] = db.execute("SELECT COUNT(*) FROM memory_states").fetchone()[0]
    table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_nodes'").fetchone()
    if table:
        stats["tree_nodes"] = db.execute("SELECT COUNT(*) FROM memory_nodes").fetchone()[0]
        stats["tree_leaves"] = db.execute("SELECT COUNT(*) FROM memory_nodes WHERE level=2").fetchone()[0]
        stats["tree_clusters"] = db.execute("SELECT COUNT(*) FROM memory_nodes WHERE level=1").fetchone()[0]
        stats["tree_domains"] = db.execute("SELECT COUNT(*) FROM memory_nodes WHERE level=0").fetchone()[0]
        stats["tree_stale"] = db.execute(
            "SELECT COUNT(*) FROM memory_nodes WHERE status <> 'ready'"
        ).fetchone()[0]
    return stats
