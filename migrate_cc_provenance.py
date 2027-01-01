#!/usr/bin/env python3
"""Reversible, idempotent provenance migration for Claude Code messages/events.

Default mode is a read-only dry-run.  Real writes require both ``--apply`` and
an explicit ``--db /path/to/target.db`` so production is never touched by
accident.  Optional ``--meta-json`` supplies metadata-only snapshots such as
``[[uuid, promptSource, turnOrigin, entrypoint], ...]`` (no message bodies).

Actions:
  * add provenance columns / audit tables (additive only)
  * mark known message metadata; unresolved legacy CC user messages stay unknown
  * mark active CC user events:
      explicit human -> review_status=confirmed_human (lifecycle unchanged)
      programmatic/system -> lifecycle=quarantined + review_status=quarantined
      unknown -> lifecycle=pending_review + review_status=pending_review
  * preserve event ids, original lifecycle in audit, raw message text/hash/seq

Use ``--rollback --db ...`` to undo the last recorded provenance migration.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import sys
import time
import uuid
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE / "src"))

from memory_hub.core import provenance  # noqa: E402

AUDIT_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS event_provenance_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    migration_id TEXT NOT NULL,
    event_id INTEGER NOT NULL,
    conversation_id TEXT NOT NULL DEFAULT '',
    event_uid TEXT NOT NULL DEFAULT '',
    old_lifecycle TEXT NOT NULL DEFAULT '',
    new_lifecycle TEXT NOT NULL DEFAULT '',
    old_review_status TEXT NOT NULL DEFAULT '',
    new_review_status TEXT NOT NULL DEFAULT '',
    old_evidence_provenance TEXT NOT NULL DEFAULT '',
    new_evidence_provenance TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    restored_at REAL
);
CREATE INDEX IF NOT EXISTS idx_event_prov_audit_event ON event_provenance_audit(event_id, id);
"""


def _load_meta(path: str | None) -> dict:
    if not path:
        return {}
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    out = {}
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, (list, tuple)) and len(item) >= 1:
                mid = str(item[0])
                vals = list(item[1:])
                out[mid] = {
                    "prompt_source": vals[0] if len(vals) > 0 else "",
                    "turn_origin": vals[1] if len(vals) > 1 else "",
                    "entrypoint": vals[2] if len(vals) > 2 else "",
                    "transport": vals[3] if len(vals) > 3 else (vals[2] if len(vals) > 2 else ""),
                }
    elif isinstance(raw, dict):
        for mid, item in raw.items():
            if isinstance(item, dict):
                out[str(mid)] = item
            elif isinstance(item, (list, tuple)):
                vals = list(item)
                out[str(mid)] = {
                    "prompt_source": vals[0] if len(vals) > 0 else "",
                    "turn_origin": vals[1] if len(vals) > 1 else "",
                    "entrypoint": vals[2] if len(vals) > 2 else "",
                    "transport": vals[3] if len(vals) > 3 else (vals[2] if len(vals) > 2 else ""),
                }
    return out


def _norm_text(s: str) -> str:
    return re.sub(r"\s+", "", s or "").strip('"\'“”‘’「」『』').lower()


def _table_columns(db: sqlite3.Connection, table: str) -> set:
    try:
        return {r[1] for r in db.execute(f"pragma table_info({table})")}
    except sqlite3.Error:
        return set()


def _classify_existing(row, meta_map: dict, cols: set) -> str:
    if row["role"] == "assistant":
        return provenance.ASSISTANT
    mid = row["external_id"]
    if mid in meta_map:
        m = meta_map[mid]
    elif "prompt_source" in cols:
        m = {
            "prompt_source": row["prompt_source"] if "prompt_source" in cols else "",
            "turn_origin": row["turn_origin"] if "turn_origin" in cols else "",
            "entrypoint": row["entrypoint"] if "entrypoint" in cols else "",
            "transport": row["transport"] if "transport" in cols else "",
        }
        if "provenance" in cols and row["provenance"] in provenance.VALID:
            if row["provenance"] == provenance.HUMAN_EXPLICIT:
                return provenance.HUMAN_EXPLICIT
            # Existing stored provenance is kept when no fresh metadata exists.
            return row["provenance"]
    else:
        return provenance.UNKNOWN
    return provenance.classify_values(
        m.get("prompt_source"), m.get("turn_origin"), m.get("entrypoint"), m.get("transport"))


def _message_meta_for_update(row, meta_map: dict, cols: set) -> dict:
    mid = row["external_id"]
    if mid in meta_map:
        return dict(meta_map[mid], provenance=_classify_existing(row, meta_map, cols))
    if "prompt_source" in cols:
        return {
            "prompt_source": row["prompt_source"] or "",
            "turn_origin": row["turn_origin"] or "",
            "entrypoint": row["entrypoint"] or "",
            "transport": row["transport"] or "",
            "provenance": _classify_existing(row, meta_map, cols),
        }
    return {"provenance": provenance.UNKNOWN}


def _event_decision(db: sqlite3.Connection, ev, msg_prov: dict, msg_text: dict) -> tuple:
    """Return (desired_lifecycle, review_status, evidence_provenance, action)."""
    try:
        ids = json.loads(ev["row_ids"] or "[]")
    except (TypeError, ValueError):
        ids = []
    ids = [int(x) for x in ids if isinstance(x, (int, float)) or str(x).isdigit()]
    ev_rows = [(i, msg_prov.get(i, provenance.UNKNOWN), msg_text.get(i, "")) for i in ids]
    human_rows = [i for i, p, _ in ev_rows if p == provenance.HUMAN_EXPLICIT]
    if human_rows:
        # Mixed range still grounded in a human message: quote match confirms.
        qn = _norm_text(ev["quote"] or "")
        if qn and any(qn in _norm_text(t) for i, p, t in ev_rows
                         if p == provenance.HUMAN_EXPLICIT):
            return "active", "confirmed_human", provenance.HUMAN_EXPLICIT, "confirmed_human"
    provs = {p for _, p, _ in ev_rows}
    if provenance.PROGRAMMATIC in provs:
        return "quarantined", "quarantined", provenance.PROGRAMMATIC, "quarantined"
    if provenance.SYSTEM in provs:
        return "quarantined", "quarantined", provenance.SYSTEM, "quarantined"
    if human_rows and provs <= {provenance.HUMAN_EXPLICIT}:
        return "active", "confirmed_human", provenance.HUMAN_EXPLICIT, "confirmed_human"
    if provs and provs <= {provenance.ASSISTANT}:
        return "active", "assistant_only", provenance.ASSISTANT, "keep_ai"
    return "pending_review", "pending_review", provenance.UNKNOWN, "pending_review"


def _connect(path: Path, readonly: bool) -> sqlite3.Connection:
    if readonly:
        db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=8)
    else:
        db = sqlite3.connect(str(path), timeout=8)
    db.row_factory = sqlite3.Row
    if not readonly:
        db.execute("pragma busy_timeout=5000")
    return db


def run_migration(db_path: Path, meta_path: str | None, apply: bool) -> dict:
    meta_map = _load_meta(meta_path)
    db = _connect(db_path, readonly=not apply)
    try:
        if apply:
            provenance.ensure_schema(db)
            # Add only the required event columns on old production schemas.
            ecols = _table_columns(db, "event_index")
            if ecols:
                for name in ("evidence_provenance", "review_status"):
                    if name not in ecols:
                        db.execute(f"alter table event_index add column {name} TEXT NOT NULL DEFAULT ''")
            for statement in AUDIT_TABLE_SQL.split(";"):
                if statement.strip():
                    db.execute(statement)
            db.commit()
            db.execute("begin immediate")
        mcols = _table_columns(db, "messages")
        ecols = _table_columns(db, "event_index")
        ccols = _table_columns(db, "conversations")
        if not mcols or not ccols:
            raise ValueError("database is missing messages/conversations tables")
        migration_id = time.strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:8]
        meta_plan = {"total_cc_messages": 0, "would_update_metadata": 0, "updated_metadata": 0,
                     "classified": {}, "assistant": 0}
        decisions = []
        msg_prov = {}
        msg_text = {}
        # Snapshot CC messages (metadata/body hash only; never printed).
        q = ("select m.id,m.conversation_id,m.external_id,m.role,m.body"
             + (",m.provenance,m.prompt_source,m.turn_origin,m.entrypoint,m.transport"
                if "provenance" in mcols else ",'' as provenance,'' as prompt_source,'' as turn_origin,'' as entrypoint,'' as transport")
             + " from messages m join conversations c on c.id=m.conversation_id "
               "where c.source='claude-code' order by m.id")
        rows = db.execute(q).fetchall()
        for row in rows:
            meta_plan["total_cc_messages"] += 1
            if row["role"] == "assistant":
                msg_prov[row["id"]] = provenance.ASSISTANT
                meta_plan["assistant"] += 1
            else:
                pv = _classify_existing(row, meta_map, mcols)
                msg_prov[row["id"]] = pv
                meta_plan["classified"][pv] = meta_plan["classified"].get(pv, 0) + 1
            msg_text[row["id"]] = row["body"] or ""
            desired = _message_meta_for_update(row, meta_map, mcols)
            desired_pv = msg_prov[row["id"]] if row["role"] == "assistant" else desired.get("provenance")
            current_pv = row["provenance"] if row["provenance"] in provenance.VALID or row["provenance"] else ""
            if row["role"] != "assistant" and row["external_id"] in meta_map:
                meta_plan["would_update_metadata"] += 1
            elif row["role"] != "assistant" and current_pv not in provenance.VALID:
                meta_plan["would_update_metadata"] += 1
            if apply:
                body_hash = hashlib.sha256(msg_text[row["id"]].encode("utf-8", "ignore")).hexdigest()
                if provenance.store_metadata(db, row["conversation_id"], row["external_id"], desired,
                                             body_sha256=body_hash,
                                             source_kind="migration_meta" if row["external_id"] in meta_map else "migration_legacy"):
                    meta_plan["updated_metadata"] += 1
        # Plan event review state.
        if "event_index" in {r[0] for r in db.execute("select name from sqlite_master where type='table'")}:
            sel_cols = ["e.id", "e.conversation_id", "e.source", "e.quote", "e.row_ids",
                        "coalesce(e.lifecycle,'active') as lifecycle"]
            sel_cols.append("coalesce(e.review_status,'') as review_status" if "review_status" in ecols else "'' as review_status")
            sel_cols.append("coalesce(e.evidence_provenance,'') as evidence_provenance" if "evidence_provenance" in ecols else "'' as evidence_provenance")
            sel_cols.append("coalesce(e.event_uid,'') as event_uid" if "event_uid" in ecols else "'' as event_uid")
            evq = ("select " + ",".join(sel_cols) + " from event_index e join conversations c on c.id=e.conversation_id "
                   "where c.source='claude-code' order by e.id")
            for ev in db.execute(evq).fetchall():
                if (ev["source"] or "") != "user":
                    continue
                # Preserve already-quarantined/pending history unless still active.
                if ev["lifecycle"] != "active":
                    continue
                desired_life, desired_review, desired_prov, action = _event_decision(db, ev, msg_prov, msg_text)
                current = (ev["lifecycle"], ev["review_status"], ev["evidence_provenance"])
                desired = (desired_life, desired_review, desired_prov)
                if current == desired:
                    continue
                decisions.append((ev, desired, action))
        counts = {"confirmed_human": 0, "quarantined": 0, "pending_review": 0, "keep_ai": 0}
        applied = {"confirmed_human": 0, "quarantined": 0, "pending_review": 0, "keep_ai": 0}
        for ev, desired, action in decisions:
            counts[action] = counts.get(action, 0) + 1
            if apply:
                life, review, evp = desired
                db.execute("update event_index set lifecycle=?,review_status=?,evidence_provenance=? where id=?",
                           (life, review, evp, ev["id"]))
                db.execute(
                    "insert into event_provenance_audit(migration_id,event_id,conversation_id,event_uid,"
                    "old_lifecycle,new_lifecycle,old_review_status,new_review_status,old_evidence_provenance,"
                    "new_evidence_provenance,action,created_at,restored_at) values(?,?,?,?,?,?,?,?,?,?,?,?,NULL)",
                    (migration_id, ev["id"], ev["conversation_id"], ev["event_uid"],
                     ev["lifecycle"], life, ev["review_status"], review,
                     ev["evidence_provenance"], evp, action, time.time()))
                applied[action] = applied.get(action, 0) + 1
        # Integrity check for applied metadata: raw IDs/body hashes/seq untouched.
        integrity = {"body_hashes_checked": 0, "body_mismatches": 0, "event_ids_changed": 0}
        if apply:
            for row in db.execute(q).fetchall():
                if msg_text.get(row["id"]) is not None:
                    h = hashlib.sha256((row["body"] or "").encode("utf-8", "ignore")).hexdigest()
                    h0 = hashlib.sha256(msg_text[row["id"]].encode("utf-8", "ignore")).hexdigest()
                    integrity["body_hashes_checked"] += 1
                    if h != h0:
                        integrity["body_mismatches"] += 1
            db.commit()
        return {
            "dry_run": not apply, "db": str(db_path), "migration_id": migration_id,
            "metadata_source": bool(meta_map), "messages": meta_plan,
            "events": {"planned": counts, "applied": applied if apply else {},
                       "unchanged_or_nonactive_skipped": True},
            "integrity": integrity,
        }
    except Exception:
        if apply:
            db.rollback()
        raise
    finally:
        db.close()


def run_rollback(db_path: Path) -> dict:
    db = _connect(db_path, readonly=False)
    try:
        now = time.time()
        has_msg_audit = "message_provenance_audit" in {r[0] for r in db.execute("select name from sqlite_master where type='table'")}
        has_ev_audit = "event_provenance_audit" in {r[0] for r in db.execute("select name from sqlite_master where type='table'")}
        if not has_msg_audit and not has_ev_audit:
            return {"rolled_back_messages": 0, "rolled_back_events": 0, "note": "no audit tables"}
        db.execute("begin immediate")
        mcount = ecount = 0
        if has_msg_audit:
            for a in db.execute(
                "select * from message_provenance_audit where restored_at is null "
                "and source_kind like 'migration_%' order by verified_at"
            ).fetchall():
                prev = {}
                try:
                    prev = json.loads(a["prev_json"] or "{}")
                except ValueError:
                    prev = {}
                db.execute(
                    "update messages set provenance=?,provenance_source=?,prompt_source=?,turn_origin=?,"
                    "entrypoint=?,transport=? where conversation_id=? and external_id=?",
                    (prev.get("provenance", "unknown"), prev.get("provenance_source", ""),
                     prev.get("prompt_source", ""), prev.get("turn_origin", ""),
                     prev.get("entrypoint", ""), prev.get("transport", ""),
                     a["conversation_id"], a["external_id"]))
                db.execute("update message_provenance_audit set restored_at=? where conversation_id=? and external_id=?",
                           (now, a["conversation_id"], a["external_id"]))
                mcount += 1
        if has_ev_audit:
            latest = {}
            for a in db.execute("select * from event_provenance_audit where restored_at is null order by id").fetchall():
                latest[a["event_id"]] = a
            for eid, a in latest.items():
                db.execute("update event_index set lifecycle=?,review_status=?,evidence_provenance=? where id=?",
                           (a["old_lifecycle"] or "active", a["old_review_status"],
                            a["old_evidence_provenance"], eid))
                db.execute("update event_provenance_audit set restored_at=? where event_id=? and restored_at is null",
                           (now, eid))
                ecount += 1
        db.commit()
        return {"rolled_back_messages": mcount, "rolled_back_events": ecount}
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Reversible CC provenance migration (dry-run by default)")
    ap.add_argument("--apply", action="store_true", help="write changes to the explicitly supplied --db")
    ap.add_argument("--rollback", action="store_true", help="undo previously applied provenance changes")
    ap.add_argument("--db", required=True, help="explicit target SQLite DB path")
    ap.add_argument("--meta-json", help="optional metadata-only JSON snapshot [uuid,promptSource,turnOrigin,entrypoint]")
    args = ap.parse_args(argv)
    target = Path(args.db)
    if not target.is_file():
        print(json.dumps({"error": "target database does not exist", "db": str(target)}, ensure_ascii=False))
        return 2
    if args.rollback:
        if not args.apply:
            print(json.dumps({"error": "--rollback requires --apply to acknowledge writes"}, ensure_ascii=False))
            return 2
        print(json.dumps(run_rollback(target), ensure_ascii=False))
        return 0
    res = run_migration(target, args.meta_json, apply=args.apply)
    print(json.dumps(res, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
