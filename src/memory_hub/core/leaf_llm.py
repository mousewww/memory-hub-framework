#!/usr/bin/env python3
"""Export/import tasks for upgrading long-conversation leaf summaries with an LLM.

Design:
- memory_nodes stays the serving table; each upgraded leaf keeps its id/pointers.
- memory_leaf_summaries is the durable cache keyed by the leaf's natural key and
  a hash of its raw messages. memory_tree.build reuses a cached summary only
  when that hash matches; changed chunks fall back to extractive until redone.
- Raw messages are never modified by this module.

Commands (JSON on stdout, diagnostics only on stderr):
  init
  status
  export --limit N [--conv-id ID] [--leaf-id ID] [--domain D] [--min-age-minutes M] [--clip-chars C]
  import                 (JSON array/object or JSONL on stdin)
"""
import argparse
import hashlib
import json
import re
import sqlite3
import sys
import time
from pathlib import Path

from memory_hub import hub_config
BASE = hub_config.SRC_DIR
DB = hub_config.DB_PATH
sys.path.insert(0, str(BASE))
from memory_hub.core.hub_facade import open_db  # noqa: E402
from memory_hub.core.memory_tree import (  # noqa: E402
    chunk_content_hash,
    ensure_leaf_summary_table,
    recompute_groups,
)

PROMPT_VERSION = "leaf-summary-zh-v1"
DEFAULT_CLIP_CHARS = 12000


def _rows_chunk(db, conv_id, seq_start, seq_end):
    return db.execute(
        """SELECT id, seq, role, body, created_at FROM messages
           WHERE conversation_id=? AND seq>=? AND seq<=? ORDER BY seq, id""",
        (conv_id, seq_start, seq_end),
    ).fetchall()


def _build_transcript(chunk, max_chars):
    parts = []
    for m in chunk:
        body = (m["body"] or "").strip()
        if not body:
            continue
        role = m["role"] or "unknown"
        parts.append(f"[seq {m['seq']} | {role}]\n{body}")
    text = "\n\n".join(parts)
    truncated = False
    if max_chars and len(text) > max_chars:
        truncated = True
        head = int(max_chars * 0.65)
        tail = max(0, max_chars - head - 90)
        omitted = len(text) - head - tail
        notice = f"\n\n[中间省略 {omitted} 字，仅依据首尾可见部分摘要，不要补写被省略内容]\n\n"
        text = text[:head] + notice + (text[-tail:] if tail else "")
    return text, truncated


def _cache_row(db, node):
    try:
        return db.execute(
            """SELECT * FROM memory_leaf_summaries
               WHERE source_conv_id=? AND source_seq_start=? AND source_seq_end=?""",
            (node["source_conv_id"], node["source_seq_start"], node["source_seq_end"]),
        ).fetchone()
    except sqlite3.OperationalError:
        return None


def cmd_init(db, args):
    ensure_leaf_summary_table(db)
    db.commit()
    return {"ok": True, "table": "memory_leaf_summaries"}


def cmd_status(db, args):
    ensure_leaf_summary_table(db)
    db.commit()
    by_mode = [dict(r) for r in db.execute(
        "SELECT kind, summary_mode, COUNT(*) AS n FROM memory_nodes GROUP BY 1,2 ORDER BY 1,2"
    )]
    backlog_rows = db.execute(
        "SELECT * FROM memory_nodes WHERE kind='leaf' AND summary_mode='chunk_extractive'"
    ).fetchall()
    pending = 0
    skipped = 0
    for n in backlog_rows:
        chunk = _rows_chunk(db, n["source_conv_id"], n["source_seq_start"], n["source_seq_end"])
        if not chunk:
            skipped += 1
            continue
        cached = _cache_row(db, n)
        if cached and cached["status"] == "ready" and cached["chunk_hash"] == chunk_content_hash(chunk):
            continue
        pending += 1
    cache_n = db.execute("SELECT COUNT(*) FROM memory_leaf_summaries WHERE status='ready'").fetchone()[0]
    return {
        "ok": True,
        "by_mode": by_mode,
        "cache_ready": cache_n,
        "chunk_llm_cache_pending_nodes": pending,
        "nodes_without_source_messages": skipped,
        "backlog_conversations": db.execute(
            "SELECT COUNT(DISTINCT source_conv_id) FROM memory_nodes WHERE kind='leaf' AND summary_mode='chunk_extractive'"
        ).fetchone()[0],
    }


def cmd_export(db, args):
    ensure_leaf_summary_table(db)
    db.commit()
    where = ["n.kind='leaf'", "n.summary_mode='chunk_extractive'"]
    params = []
    if args.leaf_id:
        where.append("n.id=?")
        params.append(args.leaf_id)
    if args.conv_id:
        where.append("n.source_conv_id=?")
        params.append(args.conv_id)
    if args.domain:
        where.append("n.domain=?")
        params.append(args.domain)
    if args.min_age_minutes:
        where.append("n.time_end <= ?")
        params.append(time.time() - args.min_age_minutes * 60)
    sql = (
        "SELECT n.* FROM memory_nodes n WHERE " + " AND ".join(where)
        + " ORDER BY n.time_end DESC, n.source_seq_start ASC"
    )
    rows = db.execute(sql, tuple(params)).fetchall()
    tasks = []
    missing = 0
    for n in rows:
        if len(tasks) >= args.limit:
            break
        if n["source_seq_start"] < 0:
            continue
        chunk = _rows_chunk(db, n["source_conv_id"], n["source_seq_start"], n["source_seq_end"])
        if not chunk:
            missing += 1
            continue
        chash = chunk_content_hash(chunk)
        cached = _cache_row(db, n)
        if cached and cached["status"] == "ready" and cached["chunk_hash"] == chash:
            continue
        transcript, truncated = _build_transcript(chunk, args.clip_chars)
        if not transcript.strip():
            continue
        tasks.append({
            "leaf_id": n["id"],
            "conv_id": n["source_conv_id"],
            "seq_start": n["source_seq_start"],
            "seq_end": n["source_seq_end"],
            "title": n["title"],
            "domain": n["domain"],
            "month": n["month"],
            "chunk_hash": chash,
            "char_count": n["char_count"],
            "transcript": transcript,
            "truncated": truncated,
            "input_chars": len(transcript),
        })
    return {"ok": True, "count": len(tasks), "missing_sources": missing, "tasks": tasks}


def _normalize_summary(text):
    text = (text or "").strip()
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _parse_results(raw):
    raw = (raw or "").strip()
    if not raw:
        return []
    try:
        val = json.loads(raw)
        if isinstance(val, dict):
            val = val.get("results", [val])
        return val if isinstance(val, list) else []
    except json.JSONDecodeError:
        out = []
        for line in raw.splitlines():
            line = line.strip()
            if line:
                out.append(json.loads(line))
        return out


def cmd_import(db, args):
    ensure_leaf_summary_table(db)
    results = _parse_results(sys.stdin.read())
    now = time.time()
    accepted, rejected = [], []
    for i, res in enumerate(results):
        try:
            conv_id = str(res["conv_id"])
            seq_start = int(res["seq_start"])
            seq_end = int(res["seq_end"])
            chunk_hash = str(res["chunk_hash"])
            summary = _normalize_summary(str(res["summary"]))
            if len(summary) < 4:
                raise ValueError("summary_too_short")
            if len(summary) > 2500:
                summary = summary[:2499].rstrip() + "…"
            chunk = _rows_chunk(db, conv_id, seq_start, seq_end)
            if not chunk:
                raise ValueError("source_chunk_missing")
            if chunk_content_hash(chunk) != chunk_hash:
                raise ValueError("chunk_hash_mismatch")
            node = db.execute(
                """SELECT id, char_count, source_conv_id, source_seq_start, source_seq_end
                   FROM memory_nodes
                   WHERE kind='leaf' AND source_conv_id=? AND source_seq_start=? AND source_seq_end=?""",
                (conv_id, seq_start, seq_end),
            ).fetchone()
            if not node:
                raise ValueError("leaf_node_missing")
            points = res.get("key_points") or res.get("key_facts") or []
            if isinstance(points, str):
                points_text = points.strip()
            else:
                points_text = "；".join(str(p).strip() for p in points if str(p).strip())
            points_text = points_text[:600]
            base_facts = f"seq {seq_start}–{seq_end} · {len(chunk)} 条 · {sum(len(m['body'] or '') for m in chunk)} 字"
            facts = (base_facts + (" ｜ " + points_text if points_text else ""))[:800]
            input_chars = int(res.get("input_chars") or 0)
            truncated = 1 if res.get("truncated") else 0
            model = str(res.get("model") or "workbuddy:hy4flash-free")[:120]
            prompt_version = str(res.get("prompt_version") or PROMPT_VERSION)[:80]
            old = _cache_row(db, node)
            created = old["created_at"] if old else now
            db.execute(
                """INSERT INTO memory_leaf_summaries
                   (source_conv_id, source_seq_start, source_seq_end, chunk_hash, summary, key_facts,
                    input_chars, truncated, model, prompt_version, status, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'ready', ?, ?)
                   ON CONFLICT(source_conv_id, source_seq_start, source_seq_end) DO UPDATE SET
                     chunk_hash=excluded.chunk_hash, summary=excluded.summary, key_facts=excluded.key_facts,
                     input_chars=excluded.input_chars, truncated=excluded.truncated, model=excluded.model,
                     prompt_version=excluded.prompt_version, status='ready', updated_at=excluded.updated_at""",
                (conv_id, seq_start, seq_end, chunk_hash, summary, facts, input_chars, truncated, model,
                 prompt_version, created, now),
            )
            db.execute(
                """UPDATE memory_nodes SET summary=?, key_facts=?, summary_mode='chunk_llm',
                       version=version+1, generated_at=?, updated_at=? WHERE id=?""",
                (summary, facts, now, now, node["id"]),
            )
            accepted.append({"leaf_id": node["id"], "conv_id": conv_id, "seq_start": seq_start, "seq_end": seq_end,
                             "summary_chars": len(summary)})
        except Exception as exc:  # per-item rejection must not lose other valid summaries
            rejected.append({"index": i, "reason": f"{type(exc).__name__}: {exc}"})
    if accepted:
        recompute_groups(db, now)
    db.commit()
    return {"ok": True, "accepted": len(accepted), "rejected": rejected, "items": accepted}


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init")
    sub.add_parser("status")
    ex = sub.add_parser("export")
    ex.add_argument("--limit", type=int, default=1)
    ex.add_argument("--conv-id")
    ex.add_argument("--leaf-id", type=int)
    ex.add_argument("--domain")
    ex.add_argument("--min-age-minutes", type=float, default=0)
    ex.add_argument("--clip-chars", type=int, default=DEFAULT_CLIP_CHARS)
    sub.add_parser("import")
    args = ap.parse_args()
    db = open_db(DB)
    try:
        fn = {"init": cmd_init, "status": cmd_status, "export": cmd_export, "import": cmd_import}[args.cmd]
        result = fn(db, args)
        json.dump(result, sys.stdout, ensure_ascii=False)
        sys.stdout.write("\n")
    finally:
        db.close()


if __name__ == "__main__":
    main()
