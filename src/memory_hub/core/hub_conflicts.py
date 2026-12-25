#!/usr/bin/env python3
"""Review and resolve Memory Hub version conflicts (append-only audit trail).

Usage:
  hub_conflicts.py list [--json]
  hub_conflicts.py resolve --keep baseline [--all]
  hub_conflicts.py resolve --keep baseline --cid CID --mid MID
"""
import argparse
import json
import sqlite3
from pathlib import Path

from memory_hub import hub_config
DB = hub_config.DB_PATH


def connect(path):
    db = sqlite3.connect(str(path), timeout=30)
    db.row_factory = sqlite3.Row
    return db


def pending_rows(db, cid=None, mid=None):
    sql = """SELECT v.cid, v.mid, v.rev, v.review, v.role, v.body, v.source_time, v.batch,
                    c.source, c.title, m.body AS baseline, m.role AS baseline_role
             FROM hub_versions v
             JOIN conversations c ON c.id = v.cid
             LEFT JOIN messages m ON m.conversation_id = v.cid AND m.external_id = v.mid
             WHERE v.review = 'pending'"""
    params = []
    if cid:
        sql += " AND v.cid = ?"
        params.append(cid)
    if mid:
        sql += " AND v.mid = ?"
        params.append(mid)
    sql += " ORDER BY v.cid, v.mid"
    return db.execute(sql, params).fetchall()


def cmd_list(args):
    with connect(DB) as db:
        rows = pending_rows(db)
        out = [
            {
                "cid": r["cid"],
                "mid": r["mid"],
                "source": r["source"],
                "title": (r["title"] or "")[:80],
                "role": r["role"],
                "baseline_chars": len(r["baseline"] or ""),
                "pending_chars": len(r["body"] or ""),
                "source_time": r["source_time"],
            }
            for r in rows
        ]
        print(json.dumps({"pending": len(out), "conflicts": out}, ensure_ascii=False, indent=2))


def cmd_resolve(args):
    if args.keep != "baseline":
        raise SystemExit("only --keep baseline is supported by this CLI")
    with connect(DB) as db:
        db.execute("BEGIN IMMEDIATE")
        rows = pending_rows(db, args.cid, args.mid)
        n = 0
        for r in rows:
            cur = db.execute(
                """UPDATE hub_versions SET review = 'resolved_keep_baseline'
                   WHERE cid = ? AND mid = ? AND rev = ? AND review = 'pending'""",
                (r["cid"], r["mid"], r["rev"]),
            )
            n += cur.rowcount
        db.commit()
        left = db.execute("SELECT COUNT(*) FROM hub_versions WHERE review = 'pending'").fetchone()[0]
    print(json.dumps({"resolved": n, "pending_left": left}, ensure_ascii=False))


def main():
    global DB
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, default=DB)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_list = sub.add_parser("list")
    p_list.add_argument("--json", action="store_true")
    p_resolve = sub.add_parser("resolve")
    p_resolve.add_argument("--keep", default="baseline", choices=["baseline"])
    p_resolve.add_argument("--all", action="store_true")
    p_resolve.add_argument("--cid")
    p_resolve.add_argument("--mid")
    args = parser.parse_args()
    if args.db:
        DB = args.db
    if args.cmd == "list":
        cmd_list(args)
    else:
        cmd_resolve(args)


if __name__ == "__main__":
    main()
