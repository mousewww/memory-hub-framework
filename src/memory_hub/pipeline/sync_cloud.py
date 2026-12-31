"""Scheduled reconciliation and support for existing two-file SSH clients."""
from pathlib import Path
from contextlib import closing
import sqlite3,collections,json,time
from memory_hub import hub_config
from memory_hub.core.hub_ingest import connect,merge,ROOT,ALLOWED
from memory_hub.core.hub_facade import norm_ts
def run(db,path,kind):
    if not path.is_file():return {'status':'missing'}
    mark=json.dumps([(f.stat().st_mtime_ns,f.stat().st_size) for f in (path,Path(str(path)+'-wal')) if f.exists()])
    prev=db.execute('select cursor_val from sync_cursors where source=?',(kind,)).fetchone()
    if prev and prev[0]==mark:return {'status':'unchanged'}
    stats=collections.Counter()
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=15)) as src:
        src.execute('pragma trusted_schema=off')
        src.execute('pragma query_only=on')
        src.execute('begin')
        if kind=='cloud-main':
            conv="SELECT 'cloud-main',id,id,title,started_at,ended_at FROM sessions"
            query="SELECT id,role,timestamp,content FROM messages WHERE session_id=? AND role IN ('user','assistant') ORDER BY id"
        elif kind=='chatgpt':
            conv="select 'chatgpt',id,id,title,null,updated_at from conversations"
            query=("select message_id,role,sent_at,body from messages "
                   "where conversation_id=? and role in ('user','assistant') "
                   "order by coalesce(sent_at,0),rowid")
        else:
            conv="select source,id,external_id,title,created_at,updated_at from conversation"
            query="""select external_id,lower(role),created_at,text from message where conversation_id=? and lower(role) in ('user','assistant')
            and lower(coalesce(kind,'')) not in ('tool','tool_call','tool_result','thinking','reasoning') order by coalesce(seq,id),id"""
        for origin,pk,ext,title,start,end in src.execute(conv):
            if kind=='omnihist' and origin not in ALLOWED-{'chatgpt'}:raise ValueError('unsupported source')
            vals=[(str(mid),role,norm_ts(t),b) for mid,role,t,b in src.execute(query,(pk,)) if isinstance(b,str) and b.strip() and mid is not None]
            msgs=[(m,i,r,t,b) for i,(m,r,t,b) in enumerate(vals)]
            if not msgs:continue
            merge(db,origin,ext,title or msgs[0][-1][:40],norm_ts(start),norm_ts(end),msgs,'legacy:'+kind,stats)
    db.execute("insert or replace into sync_cursors(source,cursor_val,updated_at) values(?,?,?)",(kind,mark,time.time()))
    return dict(stats)
def _has_changes(res: dict) -> bool:
    if not isinstance(res, dict) or res.get('status') in ('missing', 'unchanged'):
        return False
    keys = ('new_rows', 'new_sessions', 'new_conflicts', 'conflicts', 'changed_sessions')
    return any(int(res.get(k) or 0) > 0 for k in keys)


def _run_adapter(db, name: str, adapter) -> dict:
    if adapter.handler == 'sqlite':
        with db:
            db.execute('begin immediate')
            return run(db, adapter.path(), name)
    if adapter.handler == 'jsonl' and adapter.module:
        from memory_hub.core import source_adapters
        return source_adapters.load_module(adapter.module).run(db=db)
    return {}


def main() -> None:
    from memory_hub.core.source_adapters import ADAPTERS

    with closing(connect()) as db:
        failures = []
        woke = False
        for name, adapter in ADAPTERS.items():
            if adapter.handler == 'origin':
                continue
            try:
                res = _run_adapter(db, name, adapter)
                print(json.dumps({'source': name, **res}))
                if _has_changes(res):
                    woke = True
            except Exception as e:
                from memory_hub.core import hub_errors
                hub_errors.warn(f'sync.{name}', e)
                print(json.dumps({'source': name, 'error': type(e).__name__}))
                failures.append(name)
        if woke:
            from memory_hub.managers import hub_wake
            hub_wake.on_ingest(reason='sync')
        if failures:
            raise SystemExit(1)


if __name__ == '__main__':
    main()
