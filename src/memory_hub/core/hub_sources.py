#!/usr/bin/env python3
"""Ingestors that pull local and cloud-main conversation sources into the hub."""
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from memory_hub.core.hub_noise import classify_noise

from memory_hub.core.hub_core import clean_text, hash_messages, norm_ts

# -------------------- Source Ingestors --------------------

def ingest_chatgpt(db: sqlite3.Connection, path: Path) -> dict:
    if not path.exists():
        return {"source": "chatgpt", "status": "missing", "path": str(path)}
    stats = {"source": "chatgpt", "convs_updated": 0, "msgs_upserted": 0}
    with closing(sqlite3.connect(f"file:{path.resolve()}?mode=ro", uri=True)) as src:
        src.row_factory = sqlite3.Row
        convs = src.execute("SELECT id, title, updated_at FROM conversations").fetchall()
        for c in convs:
            rows = src.execute(
                "SELECT message_id, role, sent_at, body FROM messages WHERE conversation_id = ? ORDER BY COALESCE(sent_at, 0), rowid",
                (c["id"],),
            ).fetchall()
            msgs = []
            for idx, r in enumerate(rows):
                body = clean_text(r["body"])
                if not body:
                    continue
                msgs.append((r["message_id"], idx, r["role"], norm_ts(r["sent_at"]), body))
            changed, ins = upsert_conversation(
                db,
                "chatgpt",
                c["id"],
                c["title"] or "",
                f"https://chatgpt.com/c/{c['id']}",
                None,
                norm_ts(c["updated_at"]),
                msgs,
            )
            if changed:
                stats["convs_updated"] += 1
                stats["msgs_upserted"] += ins
    return stats


def ingest_omnihist(db: sqlite3.Connection, path: Path) -> dict:
    if not path.exists():
        return {"source": "omnihist", "status": "missing", "path": str(path)}
    stats = {"source": "omnihist", "convs_updated": 0, "msgs_upserted": 0}
    with closing(sqlite3.connect(f"file:{path.resolve()}?mode=ro", uri=True)) as src:
        src.row_factory = sqlite3.Row
        convs = src.execute(
            "SELECT id, source, external_id, title, created_at, updated_at FROM conversation"
        ).fetchall()
        for c in convs:
            rows = src.execute(
                """SELECT external_id, seq, role, kind, created_at, text
                   FROM message WHERE conversation_id = ?
                   ORDER BY COALESCE(seq, id), id""",
                (c["id"],),
            ).fetchall()
            msgs = []
            seq_idx = 0
            for r in rows:
                role = (r["role"] or "").lower()
                if role not in ("user", "assistant"):
                    continue
                kind = (r["kind"] or "").lower()
                if kind in ("tool", "tool_call", "tool_result", "thinking", "reasoning"):
                    continue
                body = clean_text(r["text"] or "")
                if not body:
                    continue
                msgs.append((r["external_id"], seq_idx, role, norm_ts(r["created_at"]), body))
                seq_idx += 1
            changed, ins = upsert_conversation(
                db,
                c["source"],
                c["external_id"],
                c["title"] or "",
                "",
                norm_ts(c["created_at"]),
                norm_ts(c["updated_at"]),
                msgs,
            )
            if changed:
                stats["convs_updated"] += 1
                stats["msgs_upserted"] += ins
    return stats


def ingest_cloud_main(db: sqlite3.Connection, path: Path) -> dict:
    if not path.exists():
        return {"source": "cloud-main", "status": "missing", "path": str(path)}
    stats = {"source": "cloud-main", "convs_updated": 0, "msgs_upserted": 0}
    with closing(sqlite3.connect(f"file:{path.resolve()}?mode=ro", uri=True)) as src:
        src.row_factory = sqlite3.Row
        convs = src.execute(
            "SELECT id, source, title, started_at, ended_at FROM sessions"
        ).fetchall()
        for c in convs:
            rows = src.execute(
                """SELECT id, role, content, timestamp
                   FROM messages WHERE session_id = ?
                   ORDER BY id""",
                (c["id"],),
            ).fetchall()
            msgs = []
            seq_idx = 0
            for r in rows:
                role = (r["role"] or "").lower()
                if role not in ("user", "assistant"):
                    continue
                body = clean_text(r["content"] or "")
                if not body:
                    continue
                msgs.append((str(r["id"]), seq_idx, role, norm_ts(r["timestamp"]), body))
                seq_idx += 1
            title = c["title"] or (msgs[0][4][:40].replace("\n", " ") if msgs else c["id"])
            changed, ins = upsert_conversation(
                db,
                "cloud-main",
                c["id"],
                title,
                "",
                norm_ts(c["started_at"]),
                norm_ts(c["ended_at"]) or norm_ts(c["started_at"]),
                msgs,
            )
            if changed:
                stats["convs_updated"] += 1
                stats["msgs_upserted"] += ins
    return stats


def ingest_legacy_l0(db: sqlite3.Connection, cloud_dir: Path) -> dict:
    imported = []
    now = time.time()
    for fname, key, cat in [
        ("USER.md", "legacy_cloud_user", "profile"),
        ("MEMORY.md", "legacy_cloud_memory", "memory"),
    ]:
        p = cloud_dir / fname
        if p.exists():
            content = p.read_text(encoding="utf-8", errors="ignore").strip()
            if content:
                from memory_hub.core.hub_core import save_l0_profile
                save_l0_profile(
                    db, key, content, category=cat, source="cloud-main",
                    change_reason="从云端画像文件导入/更新（legacy USER.md/MEMORY.md）",
                    change_type="import", updated_at=now, commit=False,
                )
                imported.append(key)
    return {"source": "legacy-l0", "keys": imported}


def upsert_conversation(
    db: sqlite3.Connection,
    source: str,
    external_id: str,
    title: str,
    url: str,
    created_at: float | None,
    updated_at: float | None,
    msgs: list[tuple[str, int, str, float | None, str]],
) -> tuple[bool, int]:
    """msgs: list of (external_msg_id, seq, role, created_at, body)."""
    if not msgs:
        return False, 0
    conv_id = f"{source}:{external_id}"
    c_hash = hash_messages(msgs)
    existing = db.execute(
        "SELECT content_hash, msg_count FROM conversations WHERE id = ?", (conv_id,)
    ).fetchone()
    if existing and existing["content_hash"] == c_hash and existing["msg_count"] == len(msgs):
        return False, 0

    times = [m[3] for m in msgs if m[3]]
    if created_at is None and times:
        created_at = min(times)
    if updated_at is None and times:
        updated_at = max(times)
    char_count = sum(len(m[4]) for m in msgs)

    db.execute(
        """INSERT INTO conversations (id, source, external_id, title, url, created_at, updated_at, msg_count, char_count, content_hash)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(id) DO UPDATE SET
             title = CASE WHEN excluded.title <> '' THEN excluded.title ELSE conversations.title END,
             url = CASE WHEN excluded.url <> '' THEN excluded.url ELSE conversations.url END,
             created_at = COALESCE(conversations.created_at, excluded.created_at),
             updated_at = MAX(COALESCE(conversations.updated_at, 0), COALESCE(excluded.updated_at, 0)),
             msg_count = excluded.msg_count,
             char_count = excluded.char_count,
             content_hash = excluded.content_hash""",
        (conv_id, source, external_id, title or "(untitled)", url or "", created_at, updated_at, len(msgs), char_count, c_hash),
    )

    inserted = 0
    for ext_mid, seq, role, mts, body in msgs:
        flag, nkind = classify_noise(role, body)
        cur = db.execute(
            """INSERT INTO messages (conversation_id, external_id, seq, role, created_at, body, is_noise, noise_kind)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(conversation_id, external_id) DO UPDATE SET
                 seq = excluded.seq,
                 role = excluded.role,
                 created_at = COALESCE(excluded.created_at, messages.created_at),
                 body = excluded.body,
                 is_noise = excluded.is_noise,
                 noise_kind = excluded.noise_kind
               WHERE messages.body <> excluded.body""",
            (conv_id, str(ext_mid), seq, role, mts, body, flag, nkind),
        )
        inserted += cur.rowcount
    return True, inserted
