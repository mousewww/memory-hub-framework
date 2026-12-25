#!/usr/bin/env python3
"""Prune expired daily backups and one-off manual snapshots.

Default is dry-run: prints what would be removed. Pass --apply to delete.
Keeps the newest N daily backups plus the newest backup of the last W ISO weeks,
and at most --keep-milestones one-off snapshots (oldest ones removed first).
Writes a JSON manifest so every deletion is auditable.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import shutil
import sys
import time
from pathlib import Path

from memory_hub import hub_config


def _size(p: Path) -> int:
    if p.is_file():
        return p.stat().st_size
    return sum(f.stat().st_size for f in p.rglob("*") if f.is_file())


def _remove(p: Path) -> None:
    if not p.exists():
        return
    try:
        if p.is_dir():
            shutil.rmtree(p, ignore_errors=True)
        else:
            p.unlink(missing_ok=True)
    except OSError:
        pass
    for suf in ("-shm", "-wal"):
        try:
            p.with_name(p.name + suf).unlink(missing_ok=True)
        except OSError:
            pass


def plan(*, keep_daily: int = 7, keep_weekly: int = 2, keep_milestones: int = 3,
         backups_dir: Path | None = None) -> dict:
    base = Path(backups_dir or (hub_config.BACKUPS_DIR))
    daily = base / "daily"
    files = sorted(daily.glob("????-??-??.db"), reverse=True) if daily.is_dir() else []
    keep = set(files[:keep_daily])
    seen = set()
    for p in keep:
        try:
            seen.add(dt.date.fromisoformat(p.name[:10]).isocalendar()[:2])
        except ValueError:
            pass
    for p in files[keep_daily:]:
        try:
            wk = dt.date.fromisoformat(p.name[:10]).isocalendar()[:2]
        except ValueError:
            continue
        if wk in seen:
            continue
        seen.add(wk)
        keep.add(p)
        if len(seen) >= keep_weekly:
            break
    targets = [p for p in files if p not in keep]

    manual = []
    if base.is_dir():
        for p in sorted(base.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
            if p.name.startswith("prune-manifest"):
                continue
            if p.name.startswith(("pre-", "release_", "hot-memory.db.bak-")):
                manual.append(p)
        targets.extend(manual[keep_milestones:])

    return {
        "keep_daily": sorted(p.name for p in keep),
        "keep_milestones": [p.name for p in manual[:keep_milestones]],
        "delete": [{"path": str(p), "bytes": _size(p)} for p in targets if p.exists()],
    }


def apply(plan_data: dict, *, backups_dir: Path | None = None) -> dict:
    base = Path(backups_dir or (hub_config.BACKUPS_DIR))
    base.mkdir(parents=True, exist_ok=True)
    deleted, freed = [], 0
    for item in plan_data["delete"]:
        p = Path(item["path"])
        if not p.exists():
            continue
        b = _size(p)
        _remove(p)
        deleted.append({"path": str(p), "bytes": b})
        freed += b
    manifest = {"at": time.strftime("%F %T"), "freed_bytes": freed,
                "keep_daily": plan_data["keep_daily"],
                "keep_milestones": plan_data["keep_milestones"], "deleted": deleted}
    out = base / ("prune-manifest-" + time.strftime("%Y%m%d-%H%M%S") + ".json")
    out.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"deleted": len(deleted), "freed_mb": round(freed / 1048576, 1), "manifest": out.name}


def main() -> int:
    ap = argparse.ArgumentParser(description="Prune Memory Hub backups (dry-run by default)")
    ap.add_argument("--apply", action="store_true", help="actually delete")
    ap.add_argument("--keep-daily", type=int, default=7)
    ap.add_argument("--keep-weekly", type=int, default=2)
    ap.add_argument("--keep-milestones", type=int, default=3)
    ap.add_argument("--backups-dir", type=Path, default=None)
    a = ap.parse_args()
    p = plan(keep_daily=a.keep_daily, keep_weekly=a.keep_weekly,
             keep_milestones=a.keep_milestones, backups_dir=a.backups_dir)
    if not a.apply:
        print(json.dumps({"dry_run": True, "delete_count": len(p["delete"]),
                          "freed_mb": round(sum(x["bytes"] for x in p["delete"]) / 1048576, 1),
                          "delete": p["delete"]}, ensure_ascii=False, indent=2))
        return 0
    print(json.dumps(apply(p, backups_dir=a.backups_dir), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
