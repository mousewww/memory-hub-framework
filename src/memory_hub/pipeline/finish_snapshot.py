#!/usr/bin/env python3
"""Post-T4 verification snapshot: L3 integrity vs pre-V2.1 backup, L2/manual stats, vectors, events."""
import json, sqlite3, hashlib, time, sys
from pathlib import Path
from memory_hub import hub_config
BASE = hub_config.SRC_DIR
DB = hub_config.DB_PATH
BACKUP = Path(hub_config.env("MEMORY_HUB_BASELINE_DB", "")) if hub_config.env("MEMORY_HUB_BASELINE_DB") else None
PRE_T4 = hub_config.PROFILES_DIR / "v21_snapshot_pre_t4.json"

def sha(b): return hashlib.sha256(b).hexdigest()

def main():
    db = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    q = lambda s: db.execute(s).fetchone()[0]
    bdb = sqlite3.connect(f"file:{BACKUP}?mode=ro", uri=True) if BACKUP and BACKUP.exists() else None
    old = {}
    if bdb:
        for r in bdb.execute("select id,conversation_id,seq,role,body,created_at from messages"):
            old[r[0]] = r[1:]
    cur = {}
    for r in db.execute("select id,conversation_id,seq,role,body,created_at from messages"):
        cur[r[0]] = r[1:]
    same = changed = missing = 0
    for mid, row in old.items():
        if mid not in cur: missing += 1
        elif cur[mid] == row: same += 1
        else: changed += 1
    added = [m for m in cur if m not in old]
    msg_ok = missing == 0 and changed == 0
    l3 = {
        "current_messages": len(cur), "backup_messages": len(old),
        "identical_rows": same, "changed_rows": changed, "missing_rows": missing,
        "new_rows": len(added), "new_row_ids_sample": added[:5], "intact": msg_ok,
    }
    h = hashlib.sha256()
    for (cid, seq, role, body, ts) in db.execute("select conversation_id, seq, role, body, created_at from messages order by conversation_id, seq"):
        h.update(json.dumps([cid, seq, role, body, ts], ensure_ascii=False).encode())
    l1 = hashlib.sha256()
    for r in db.execute("select * from l1_topics order by id"):
        l1.update(json.dumps(r, ensure_ascii=False).encode())
    pre = json.loads(PRE_T4.read_text()) if PRE_T4.exists() else {}
    manual_diff = None
    if bdb:
        cols = "conversation_id,title,summary,decisions,entities,tags,updated_at,source_hash,distill_mode,model"
        oldm = {r[0]: r for r in bdb.execute(f"select {cols} from l2_digests where model='manual'")}
        curm = {r[0]: r for r in db.execute(f"select {cols} from l2_digests where model='manual'")}
        diffs = [k for k in oldm if oldm[k] != curm.get(k)]
        manual_diff = {"old": len(oldm), "now": len(curm), "changed": diffs}
    rows = db.execute("select model, distill_mode, count(*) from l2_digests group by 1,2 order by 3 desc").fetchall()
    stale = q("select count(*) from l2_digests where distill_mode='stale'")
    non_manual = q("select count(*) from l2_digests where coalesce(model,'')<>'manual'")
    fresh_llm = q(f"select count(*) from l2_digests where distill_mode='llm' and {hub_config.model_family_sql()}")
    len_stats = db.execute(
        f"select min(length(summary)), avg(length(summary)), max(length(summary)) "
        f"from l2_digests where distill_mode='llm' and {hub_config.model_family_sql()}"
    ).fetchone()
    ckpt = q("select count(*) from sqlite_master where type='table' and name='l2_segment_checkpoints'")
    ckpt_rows = q("select count(*) from l2_segment_checkpoints") if ckpt else 0
    snap = {
        "at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "l3_messages": l3,
        "conversations": q("select count(*) from conversations"),
        "l1_topics": q("select count(*) from l1_topics"),
        "l1_topics_sha256": l1.hexdigest(),
        "l1_matches_pre_t4": l1.hexdigest() == pre.get("l1_topics_sha"),
        "memory_nodes": q("select count(*) from memory_nodes"),
        "l0_profile": q("select count(*) from l0_profile"),
        "l2_digests": q("select count(*) from l2_digests"),
        "l2_manual": q("select count(*) from l2_digests where model='manual'"),
        "l2_manual_unchanged": manual_diff,
        "l2_backup_rows": q("select count(*) from l2_digests_v21_backup"),
        "l2_backup_manual_unchanged": (lambda: None)(),
        "l2_stale_left": stale,
        "l2_non_manual": non_manual,
        "l2_fresh_llm": fresh_llm,
        "l2_distribution": rows,
        "l2_summary_chars_min_avg_max": len_stats,
        "l2_segment_checkpoints_left": ckpt_rows,
        "l2_vectors": q("select count(*) from l2_vectors"),
        "l2_vectors_models": db.execute("select model,count(*) from l2_vectors group by 1").fetchall(),
        "events": q("select count(*) from event_index"),
        "event_conversations": q("select count(distinct conversation_id) from event_index"),
    }
    out = hub_config.PROFILES_DIR / "v21_snapshot_post_t4.json"
    out.write_text(json.dumps(snap, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(json.dumps(snap, ensure_ascii=False, indent=2, default=str))
    return 0 if (msg_ok and stale == 0 and fresh_llm == non_manual) else 1

if __name__ == "__main__":
    sys.exit(main())
