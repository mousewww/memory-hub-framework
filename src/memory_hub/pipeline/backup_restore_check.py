#!/usr/bin/env python3
"""Validate the newest daily backup by opening it read-only, running integrity
checks, and doing a real copy-restore read in a temp directory."""
import json
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

from memory_hub import hub_config
DAILY = hub_config.BACKUP_DAILY_DIR
OUT = hub_config.PROFILES_DIR / "backup_restore_check.json"


def main():
    files = sorted(DAILY.glob("????-??-??.db"))
    if not files:
        res = {"at": time.strftime("%Y-%m-%d %H:%M:%S"), "ok": False, "error": "no daily backup"}
        OUT.write_text(json.dumps(res, ensure_ascii=False, indent=2))
        print(json.dumps(res, ensure_ascii=False))
        return 1
    latest = files[-1]
    res = {"at": time.strftime("%Y-%m-%d %H:%M:%S"), "backup": str(latest),
           "size_mb": round(latest.stat().st_size / 1048576, 1), "ok": False}
    try:
        con = sqlite3.connect(f"file:{latest}?mode=ro", uri=True, timeout=30)
        integrity = con.execute("pragma integrity_check").fetchone()[0]
        quick = con.execute("pragma quick_check").fetchone()[0]
        counts = {}
        for t in ("messages", "conversations", "l2_digests", "event_index", "l0_profile",
                  "l0_profile_history", "memory_states", "retrieval_feedback"):
            try:
                counts[t] = con.execute(f"select count(*) from {t}").fetchone()[0]
            except sqlite3.Error:
                counts[t] = None
        con.close()
        with tempfile.TemporaryDirectory() as td:
            cp = Path(td) / "restore.db"
            shutil.copy2(latest, cp)
            c2 = sqlite3.connect(f"file:{cp}?mode=ro", uri=True)
            sample = c2.execute("select count(*) from messages").fetchone()[0]
            c2.close()
        res.update({"integrity": integrity, "quick_check": quick, "counts": counts,
                    "restored_messages_read": sample,
                    "ok": integrity == "ok" and quick == "ok" and sample == counts.get("messages")})
    except Exception as exc:
        res["error"] = str(exc)[:300]
    OUT.write_text(json.dumps(res, ensure_ascii=False, indent=2))
    print(json.dumps(res, ensure_ascii=False))
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
