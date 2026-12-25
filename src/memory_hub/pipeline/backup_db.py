#!/usr/bin/env python3
import os,sqlite3,time
from pathlib import Path
from memory_hub import hub_config
out=hub_config.BACKUP_DAILY_DIR
out.mkdir(parents=True,exist_ok=True,mode=0o700)
day=time.strftime('%Y-%m-%d')
tmp=out/(day+'.tmp')
dst=out/(day+'.db')
if tmp.exists(): tmp.unlink()
src=sqlite3.connect(hub_config.DB_PATH.as_uri()+'?mode=ro',uri=True)
backup=sqlite3.connect(str(tmp))
try:
    src.backup(backup)
    assert backup.execute('pragma quick_check').fetchone()[0]=='ok'
finally:
    backup.close();src.close()
try:
    os.chmod(tmp,0o600)
except OSError:
    pass
os.replace(tmp,dst)
def prune_daily(out_dir, keep_daily=7, keep_weekly=2):
    """Keep the newest N daily backups plus the newest backup of each of the last
    few ISO weeks (weekly archive). Older daily files and their stray WAL/SHM files
    are removed; manual snapshots outside backups/daily are never touched."""
    import datetime as _dt
    files = sorted(out_dir.glob('????-??-??.db'), reverse=True)
    keep = set()
    for p in files[:keep_daily]:
        keep.add(p.name)
    seen_weeks = set()
    for p in files[:keep_daily]:
        try:
            seen_weeks.add(_dt.date.fromisoformat(p.name[:10]).isocalendar()[:2])
        except ValueError:
            pass
    week_order = []
    for p in files[keep_daily:]:
        try:
            d = _dt.date.fromisoformat(p.name[:10])
        except ValueError:
            continue
        key = d.isocalendar()[:2]
        if key in seen_weeks:
            continue
        seen_weeks.add(key)
        week_order.append(p.name)
        if len(week_order) >= keep_weekly:
            break
    keep.update(week_order)
    removed = []
    for p in files:
        if p.name not in keep:
            for suffix in ('', '-shm', '-wal'):
                q = p.with_name(p.name + suffix)
                if q.exists():
                    q.unlink()
            removed.append(p.name)
    # tidy orphan shm/wal files whose .db is already gone
    for q in list(out_dir.glob('????-??-??.db-shm')) + list(out_dir.glob('????-??-??.db-wal')):
        if not q.with_name(q.name[:-4]).exists():
            q.unlink()
    return {'kept': sorted(keep, reverse=True), 'removed': removed}


_pr = prune_daily(out)
print('verified backup:',dst,'kept_daily=',len(_pr['kept']),'removed=',len(_pr['removed']))
