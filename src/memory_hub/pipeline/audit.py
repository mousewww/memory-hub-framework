#!/usr/bin/env python3
"""V2.1 event-index audit and deterministic backfill.

Audit (always): every event's row_ids -> message roles, verbatim quote check,
time-gee check. With --apply:
  - add V2.1 columns (kind, stated_at, event_ts) and indexes
  - backfill stated_at from evidence messages
  - re-ground event_time against conversation text (clear + confidence=low when ungrounded)
  - remap/clear non-verbatim quotes for role-consistent rows
It never relabels a role-mismatched event to hide a bad attribution; those rows
must be re-extracted (T7 runner handles the target conversation set).
"""
import argparse
import json
import re
import sqlite3
import sys
import time
from pathlib import Path

from memory_hub import hub_config
BASE = hub_config.SRC_DIR
sys.path.insert(0, str(BASE))

from memory_hub.events import event_build  # noqa: E402


def connect_ro(db_path):
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    return db


def connect_rw(db_path):
    from memory_hub.core.hub_ingest import connect
    return connect(Path(db_path))


def role_for(db, ids):
    if not ids:
        return set()
    q = "select distinct role from messages where id in (%s)" % ",".join("?" * len(ids))
    return {r[0] for r in db.execute(q, ids)}


def derive_source(roles):
    if roles == {"user"}:
        return "user"
    if roles == {"assistant"}:
        return "ai"
    if roles:
        return "mixed"
    return ""


def audit_and_migrate(db_path, apply=False):
    db = connect_rw(db_path) if apply else connect_ro(db_path)
    if apply:
        event_build.ensure_event_schema(db)
        db.commit()
    cols = {r[1] for r in db.execute("pragma table_info(event_index)")}
    rows = db.execute("select * from event_index order by id asc").fetchall()
    stats = {
        "total": len(rows), "source_role_mismatch": 0, "empty_source": 0,
        "user_no_row_ids": 0, "quote_invalid": 0, "quote_remapped": 0,
        "quote_empty": 0, "time_checked": 0, "time_cleared": 0, "time_ok": 0,
        "time_unknown": 0, "stated_at_backfilled": 0,
    }
    conv_bodies = {}
    n_upd = 0
    for r in rows:
        rid = r["id"]
        ids = []
        try:
            ids = json.loads(r["row_ids"] or "[]")
        except Exception:
            ids = []
        roles = role_for(db, ids)
        src = r["source"] or ""
        derived = derive_source(roles)
        mismatch = bool(derived) and src != derived
        if not src:
            stats["empty_source"] += 1
        if mismatch:
            stats["source_role_mismatch"] += 1
        if src == "user" and not ids:
            stats["user_no_row_ids"] += 1
        cid = r["conversation_id"]
        if cid not in conv_bodies:
            conv_bodies[cid] = [x[0] for x in db.execute("select body from messages where conversation_id=?", (cid,))]
        bodies = conv_bodies[cid]
        updates = {}
        quote = r["quote"] or ""
        quote_verbatim = False
        if quote.strip():
            qn = event_build._norm_text(quote)
            cited_bodies = []
            if ids:
                cited_bodies = [x[0] for x in db.execute(
                    "select body from messages where id in (%s)" % ",".join("?" * len(ids)), ids)]
            if any(qn in event_build._norm_text(b) for b in cited_bodies):
                quote_verbatim = True
            else:
                matched = event_build._resolve_quote_evidence(db, cid, ids, quote)
                if matched:
                    quote_verbatim = True
                    stats["quote_remapped"] += 1
                    if apply and not mismatch and matched != ids:
                        updates["row_ids"] = json.dumps(matched)
                        ids = matched
                        roles = role_for(db, ids)
                else:
                    stats["quote_invalid"] += 1
                    if apply and not mismatch:
                        updates["quote"] = ""
                        updates["confidence"] = "low"
        else:
            stats["quote_empty"] += 1
        # stated_at
        stated_at = r["stated_at"] if "stated_at" in cols else None
        if ids:
            rr = db.execute(
                "select created_at from messages where id in (%s) and created_at is not null" % ",".join("?" * len(ids)), ids
            ).fetchall()
            maxt = max((x[0] for x in rr), default=None)
            if maxt is not None and stated_at != maxt:
                stated_at = maxt
                stats["stated_at_backfilled"] += 1
                if apply:
                    updates["stated_at"] = stated_at
        # event_time grounding
        et_raw = r["event_time"] or ""
        stored_time, ets, dropped = event_build._ground_event_time(et_raw, bodies, stated_at)
        stats["time_checked"] += 1
        if not et_raw:
            stats["time_unknown"] += 1
        elif dropped:
            stats["time_cleared"] += 1
        else:
            stats["time_ok"] += 1
        if apply:
            if r["event_time"] != stored_time:
                updates["event_time"] = stored_time
            if ("event_ts" not in cols) or r["event_ts"] != ets:
                updates["event_ts"] = ets
            if updates:
                sets = ",".join(f"{k}=?" for k in updates)
                db.execute(f"update event_index set {sets} where id=?", (*updates.values(), rid))
                n_upd += 1
    if apply:
        db.commit()
    stats["updated_rows"] = n_upd
    if not apply:
        db.close()
    return stats


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(hub_config.DB_PATH))
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    res = audit_and_migrate(a.db, apply=a.apply)
    print(json.dumps({"db": a.db, "applied": a.apply, "time": time.strftime("%Y-%m-%d %H:%M:%S"), **res}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
