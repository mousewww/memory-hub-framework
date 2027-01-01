"""One SQLite transaction per validated batch. No deletion inferred from an omission."""
import hashlib,json,sqlite3,time,os,contextlib,collections
from memory_hub import hub_config
from pathlib import Path
from memory_hub.core.hub_noise import classify_noise, ensure_noise_columns
from memory_hub.core import hub_errors, provenance
ROOT=hub_config.BASE_DIR
DB=hub_config.DB_PATH
ALLOWED=set(hub_config.ALLOWED_SOURCES)
SCHEMA="""
CREATE TABLE IF NOT EXISTS hub_receipts(batch TEXT PRIMARY KEY,parent TEXT,arrived REAL,stats TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS hub_versions(cid TEXT,mid TEXT,rev TEXT,role TEXT,body TEXT,
source_time REAL,batch TEXT,seen_at REAL,review TEXT,PRIMARY KEY(cid,mid,rev));
CREATE TABLE IF NOT EXISTS hub_digest_log(cid TEXT,old_hash TEXT,saved REAL,payload TEXT,PRIMARY KEY(cid,old_hash));
CREATE TABLE IF NOT EXISTS hub_note_log(layer TEXT,note TEXT,saved REAL,payload TEXT,PRIMARY KEY(layer,note,saved));
CREATE TABLE IF NOT EXISTS hub_sources(source TEXT PRIMARY KEY,ingested REAL,last_batch TEXT,observed_rows INTEGER,source_latest REAL);
CREATE INDEX IF NOT EXISTS hub_recent ON messages(created_at DESC,id DESC);
CREATE INDEX IF NOT EXISTS hub_recent_role ON messages(role,created_at DESC,id DESC);
"""
def connect(path=DB):
    db=sqlite3.connect(Path(path).absolute().as_uri()+'?mode=rw',uri=True,timeout=25)
    db.row_factory=sqlite3.Row
    db.execute('pragma foreign_keys=on')
    db.execute('pragma synchronous=FULL')
    # Self-provision the hub tables so a fresh database works without a
    # separate migrate step (migrate() additionally refreshes stale digests).
    # This runs on a fresh connection before any transaction is opened.
    db.executescript(SCHEMA)
    ensure_noise_columns(db)
    provenance.ensure_schema(db)
    from memory_hub.managers import hub_review
    hub_review.ensure_schema(db, commit=True)
    return db
def digest(msgs):
    return hashlib.sha256(json.dumps(msgs,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()
def refresh(db,cid,force=False):
    c=db.execute('select * from conversations where id=?',(cid,)).fetchone()
    if c['source']=='manual':return
    old=db.execute('select * from l2_digests where conversation_id=?',(cid,)).fetchone()
    if old and not force and old['source_hash']==c['content_hash']:return
    # Never overwrite an LLM digest with the cheap extractive fallback.  A
    # mismatched source_hash marks it stale; distill_l2 can then refresh it.
    if old and old['distill_mode']=='llm' and old['source_hash']!=c['content_hash']:
        return
    mcols={r[1] for r in db.execute('pragma table_info(messages)')}
    if 'provenance' in mcols:
        rows=list(db.execute('select role,body,coalesce(provenance,\'\') from messages where conversation_id=? order by seq,id',(cid,)))
    else:
        rows=[(r[0],r[1],'') for r in db.execute('select role,body from messages where conversation_id=? order by seq,id',(cid,))]
    if not rows:return
    if old:
        db.execute("insert or ignore into hub_digest_log values(?,?,?,?)",(cid,old['source_hash'],time.time(),json.dumps(dict(old),ensure_ascii=False)))
    if c['source']=='claude-code':
        users=[r[1] for r in rows if r[0]=='user' and (r[2] or 'unknown')=='human_explicit']
        tasks=[r[1] for r in rows if r[0]=='user' and (r[2] or 'unknown')!='human_explicit']
    else:
        users=[r[1] for r in rows if r[0]=='user']
        tasks=[]
    assistants=[r[1] for r in rows if r[0]=='assistant']
    parts=[]
    for tag,body,n in [('首问',users[0] if users else '',95),('最近提问',users[-1] if len(users)>1 else '',160),
                       ('程序任务指令(非本人陈述)',tasks[0] if tasks else '',95),('助手答复节选',assistants[-1] if assistants else '',100)]:
        if body:parts.append(tag+' · '+' '.join(body[:n+20].split())[:n])
    summary=' | '.join(parts) or '参见原文'
    if c['source']=='claude-code' and tasks:
        summary += ' 【来源标注：含程序任务/非人工等非本人来源，不作个人事实】'
    db.execute("""INSERT INTO l2_digests(conversation_id,source,title,summary,updated_at,source_hash,distill_mode,model)
        VALUES(?,?,?,?,?,?,'rule','extract-v2')
        ON CONFLICT(conversation_id) DO UPDATE SET title=excluded.title,summary=excluded.summary,
        decisions='',entities='',tags='',updated_at=excluded.updated_at,source_hash=excluded.source_hash,
        distill_mode=excluded.distill_mode,model=excluded.model""",(cid,c['source'],c['title'],summary,c['updated_at'],c['content_hash']))
def migrate(path=DB):
    with contextlib.closing(connect(path)) as db:
        db.executescript(SCHEMA)
        with db:
            db.execute('begin immediate')
            ids=list(db.execute("""select c.id from conversations c left join l2_digests d on c.id=d.conversation_id
                where c.source!='manual' and (d.conversation_id is null or
                      (d.distill_mode<>'llm' and d.source_hash <> c.content_hash))"""))
            for row in ids:refresh(db,row[0])
            print('refreshed stale digests',len(ids))
def valid_id(v):
    if not isinstance(v,str) or not 0<len(v)<=768 or any(ord(x)<32 for x in v):raise ValueError('invalid identity')
    return v
def ts(v):
    if v is None:return None
    v=float(v)
    if not 0<v<32503680000:raise ValueError('bad timestamp')
    return v
def _msg_meta(m):
    """Accept legacy 5-tuples and extended 6-tuples (last item = metadata dict)."""
    return m[5] if len(m) > 5 and isinstance(m[5], dict) else None


def _apply_metadata_map(db, cid, meta_by_mid, stats, source_kind="metadata"):
    """Backfill provenance for already-synced messages without touching text/seq/hash."""
    if not isinstance(meta_by_mid, dict):
        return 0
    updated = 0
    for mid, meta in meta_by_mid.items():
        row = db.execute("select id,body from messages where conversation_id=? and external_id=?",
                         (cid, str(mid))).fetchone()
        if row is None or not isinstance(meta, dict):
            continue
        body_hash = hashlib.sha256((row[1] or "").encode("utf-8", "ignore")).hexdigest()
        if provenance.store_metadata(db, cid, str(mid), meta, body_sha256=body_hash,
                                     source_kind=source_kind):
            updated += 1
    if updated:
        stats["provenance_updated"] = int(stats.get("provenance_updated", 0)) + updated
    return updated


def merge(db,cid_source,ext,title,created,updated,msgs,batch,stats):
    if not msgs:return
    src=cid_source; cid=src+':'+valid_id(str(ext))
    if src not in ALLOWED|{'cloud-main'}:raise ValueError('source')
    old=db.execute('select * from conversations where id=?',(cid,)).fetchone()
    title=(title or '')[:1024]
    if not old:
        db.execute("insert into conversations(id,source,external_id,title,url,created_at,updated_at) values(?,?,?,?,?,?,?)",
            (cid,src,str(ext),title or '(untitled)',('https://chatgpt.com/c/'+str(ext)) if src=='chatgpt' else '',ts(created),ts(updated)))
        stats['new_sessions']+=1
    existing={r['external_id']:r for r in db.execute('select id,seq,external_id,role,created_at,body from messages where conversation_id=?',(cid,))}
    used=set()
    changed=False
    meta_changed=False
    hints={}
    for item in msgs:
        # v2 protocol keeps the original 5 fields.  An optional 6th field is a
        # metadata dict accepted by this receiver; old senders remain valid.
        mid,seq,role,stamp,body = item[:5]
        meta = _msg_meta(item)
        if (not isinstance(mid,str) or mid in used or role not in ('user','assistant')
                or not isinstance(body,str) or not body.strip() or len(body)>8000000):
            raise ValueError('message')
        valid_id(mid)
        used.add(mid)
        stamp=ts(stamp)
        seq=int(seq)
        hints[mid]=seq
        prev=existing.get(mid)
        if meta is not None and role != 'assistant':
            norm_meta = provenance.normalize_metadata(meta)
            prov = {**norm_meta, 'provenance_source': 'metadata'}
        elif meta is not None:
            norm_meta = provenance.normalize_metadata(meta)
            prov = {**norm_meta, 'provenance': provenance.ASSISTANT, 'provenance_source': 'role_assistant'}
        elif role == 'assistant':
            norm_meta = provenance.normalize_metadata({})
            prov = {**norm_meta, 'provenance': provenance.ASSISTANT, 'provenance_source': 'role_assistant'}
        elif src == 'claude-code':
            norm_meta = provenance.normalize_metadata({})
            prov = {**norm_meta, 'provenance': provenance.UNKNOWN, 'provenance_source': 'legacy_unknown'}
        else:
            norm_meta = provenance.normalize_metadata({})
            prov = {**norm_meta, 'provenance': provenance.HUMAN_EXPLICIT if role == 'user' else provenance.ASSISTANT,
                    'provenance_source': 'non_cc_role'}
        if prev is None:
            flag, nkind = classify_noise(role, body)
            db.execute(
                'insert into messages(conversation_id,external_id,seq,role,created_at,'
                'body,is_noise,noise_kind,provenance,provenance_source,prompt_source,turn_origin,entrypoint,transport) '
                'values(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (cid,mid,seq,role,stamp,body,flag,nkind,prov['provenance'],prov['provenance_source'],
                 prov['prompt_source'],prov['turn_origin'],prov['entrypoint'],prov['transport']))
            if meta is not None and role != 'assistant':
                bh = hashlib.sha256(body.encode('utf-8','ignore')).hexdigest()
                try:
                    new_id = db.execute("select id from messages where conversation_id=? and external_id=?",
                                        (cid, mid)).fetchone()[0]
                    db.execute(
                        "insert or replace into message_provenance_audit(conversation_id,external_id,message_id,"
                        "body_sha256,provenance,provenance_source,prompt_source,turn_origin,entrypoint,transport,"
                        "prev_json,source_kind,verified_at,restored_at) values(?,?,?,?,?,?,?,?,?,?,?,?,?,NULL)",
                        (cid,mid,new_id,bh,prov['provenance'],prov['provenance_source'],prov['prompt_source'],
                         prov['turn_origin'],prov['entrypoint'],prov['transport'],'{}','metadata',time.time()))
                except sqlite3.Error:
                    pass
            stats['new_rows']+=1;changed=True
        elif prev['role']!=role or prev['body']!=body:
            # Never silently pick the longer revision. Keep the confirmed text searchable.
            for rr,bb,when,state in [(prev['role'],prev['body'],prev['created_at'],'baseline'),(role,body,stamp,'pending')]:
                added=db.execute('insert or ignore into hub_versions values(?,?,?,?,?,?,?,?,?)',
                    (cid,mid,digest([rr,bb]),rr,bb,when,batch,time.time(),state)).rowcount
                if state=='pending' and added:stats['new_conflicts']+=1
            stats['conflicts']+=1
        else:
            stats['same']+=1
            if prev['created_at'] is None and stamp is not None:
                db.execute('update messages set created_at=? where id=?',(stamp,prev['id']));changed=True
            if meta is not None:
                body_hash = hashlib.sha256((prev['body'] or '').encode('utf-8','ignore')).hexdigest()
                if provenance.store_metadata(db, cid, mid, meta, body_sha256=body_hash,
                                             source_kind='metadata'):
                    meta_changed = True
                    stats['provenance_updated'] = int(stats.get('provenance_updated', 0)) + 1
    if not changed:
        # Metadata-only updates never rewrite text, seq, content_hash, digest or cursor.
        return
    rows=db.execute("select id,external_id,seq,role,created_at,body from messages where conversation_id=? order by seq,id",(cid,)).fetchall()
    # Keep existing sequence for an equal timestamp. A slice may start at zero.
    if all(r['created_at'] is not None for r in rows):
        rows.sort(key=lambda r:(r['created_at'],r['seq'],r['id']))
    else:
        rows.sort(key=lambda r:(r['seq'],r['id']))
    db.executemany('update messages set seq=? where id=?',[(i,r['id']) for i,r in enumerate(rows) if i!=r['seq']])
    norm=[(r['external_id'],i,r['role'],r['created_at'],r['body']) for i,r in enumerate(rows)]
    times=[r['created_at'] for r in rows if r['created_at'] is not None]
    low=[v for v in [ts(created),old['created_at'] if old else None,*times] if v is not None]
    high=[v for v in [ts(updated),old['updated_at'] if old else None,*times] if v is not None]
    keep_title=old['title'] if old and old['title'] not in ('','(untitled)') else (title or '(untitled)')
    db.execute('update conversations set msg_count=?,char_count=?,title=?,created_at=?,updated_at=?,content_hash=? where id=?',
        (len(rows),sum(len(r['body']) for r in rows),keep_title,min(low,default=None),max(high,default=None),digest(norm),cid))
    refresh(db,cid,True);stats['changed_sessions']+=1
    from memory_hub.managers import hub_review
    stats['endorsements']=len(hub_review.scan_conversation(db,cid))
def ingest_batch(payload,ident,path=DB):
    if payload.get('v')!=2: raise ValueError('version')
    parent=payload.get('parent','')
    with contextlib.closing(connect(path)) as db,db:
        # Provision review tables before the transaction; inside it every write
        # (messages, versions, digests, endorsements, sources, receipt) is atomic.
        from memory_hub.managers import hub_review
        hub_review.ensure_schema(db, commit=True)
        provenance.ensure_schema(db)
        db.execute('begin immediate')
        previous=db.execute('select stats from hub_receipts where batch=?',(ident,)).fetchone()
        if previous:return {'replay':True,'new_rows':0,'new_conflicts':0}
        if parent and not db.execute('select 1 from hub_receipts where batch=?',(parent,)).fetchone():raise ValueError('receipt mismatch; use --reconcile')
        stats=collections.Counter(new_rows=0,new_sessions=0,new_conflicts=0)
        seen=set()
        prov_map = payload.get('provenance') if isinstance(payload.get('provenance'), dict) else {}
        for src,ext,title,created,updated,msgs in payload['conversations']:
            if src not in ALLOWED or (src,ext) in seen or not msgs:raise ValueError('invalid batch')
            seen.add((src,ext))
            meta_by_mid = prov_map.get(src+':'+str(ext), prov_map.get(str(ext), {})) if src == 'claude-code' else {}
            if isinstance(meta_by_mid, dict) and meta_by_mid:
                msgs = [list(m[:5]) + [meta_by_mid[m[0]]] if m[0] in meta_by_mid and isinstance(meta_by_mid[m[0]],dict) else m for m in msgs]
            merge(db,src,ext,title,created,updated,msgs,ident,stats)
        # Optional top-level provenance map keeps message arrays strictly 5-field
        # compatible with old receivers.  It can also backfill already-synced rows.
        prov_map = payload.get('provenance') if isinstance(payload.get('provenance'), dict) else {}
        for key, meta_by_mid in prov_map.items():
            cid = str(key)
            if ':' not in cid:
                cid = 'claude-code:' + cid
            if cid.split(':',1)[0] != 'claude-code':
                continue
            _apply_metadata_map(db, cid, meta_by_mid, stats, source_kind='snapshot_metadata')
        for src,data in payload['coverage'].items():
            if src not in ALLOWED or int(data[0])<=0:raise ValueError('empty source')
            db.execute('insert or replace into hub_sources values(?,?,?,?,?)',(src,time.time(),ident,int(data[0]),ts(data[1])))
        stats['delta_conversations']=len(seen)
        db.execute('insert into hub_receipts values(?,?,?,?)',(ident,parent,time.time(),json.dumps(stats)))
        return dict(stats)
if __name__=='__main__':migrate()
