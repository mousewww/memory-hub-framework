#!/usr/bin/env python3
"""Shared backlog/runner helpers for the V2.1 maintenance scripts."""
import os
import sqlite3
from pathlib import Path
from memory_hub import hub_config
from memory_hub.core import hub_errors


def l2_backlog(db):
    return db.execute(
        f"""select count(*) from l2_digests d join conversations c on c.id=d.conversation_id
           where coalesce(d.model,'')<>'manual'
             and (d.distill_mode='stale'
                  or not (d.distill_mode='llm' and {hub_config.model_family_sql('d.model')})
                  or d.source_hash<>c.content_hash)"""
    ).fetchone()[0]


def l2_counts(db):
    q = lambda s: db.execute(s).fetchone()[0]
    stale = q("select count(*) from l2_digests where distill_mode='stale'")
    blocked = q(
        "select count(*) from l2_digests d where d.distill_mode='stale' "
        "and d.conversation_id in (select cid from l2_distill_attempts where attempts>=3)"
    )
    pending = q(f"select count(*) from l2_digests where coalesce(model,'')<>'manual' and not (distill_mode='llm' and {hub_config.model_family_sql()})")
    outdated = q("select count(*) from l2_digests d join conversations c on c.id=d.conversation_id "
                 "where coalesce(d.model,'')<>'manual' and d.source_hash<>c.content_hash")
    fresh = q(f"select count(*) from l2_digests where distill_mode='llm' and {hub_config.model_family_sql()}")
    non_manual = q(f"select count(*) from l2_digests where coalesce(model,'')<>'manual'")
    ckpt = 0
    try:
        ckpt = q("select count(*) from l2_segment_checkpoints")
    except sqlite3.Error:
        pass
    return {"stale": stale, "blocked": blocked, "pending": pending, "outdated": outdated,
            "fresh_llm": fresh, "non_manual": non_manual, "checkpoints_left": ckpt}


def mark_l2_pending_stale(db: sqlite3.Connection) -> int:
    n = db.execute(
        f"""update l2_digests set distill_mode='stale'
           where coalesce(model,'')<>'manual' and distill_mode<>'stale'
             and (not (distill_mode='llm' and {hub_config.model_family_sql()})
                  or source_hash <> (select content_hash from conversations c where c.id=l2_digests.conversation_id))"""
    ).rowcount
    # Commit even for a zero-row UPDATE: sqlite3 still opened a write transaction.
    db.commit()
    return n


def event_backlog_cids(db, limit):
    try:
        from memory_hub.events import event_build
        event_build.ensure_event_schema(db)
    except Exception as e:
        hub_errors.alert("pipeline.event_schema", e)
        raise
    rows = db.execute(
        """select c.id from conversations c
           left join event_conv_state s on s.cid=c.id
           where c.source<>'manual' and c.msg_count>0
             and (s.cid is null or s.content_hash<>c.content_hash)
           order by c.updated_at desc limit ?""",
        (int(limit),),
    ).fetchall()
    return [r[0] for r in rows]


def other_runners(mine=None):
    return hub_config.other_runners()
