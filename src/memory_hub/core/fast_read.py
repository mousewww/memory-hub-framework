"""Bounded literal search, stable original-message paging and read-only connections."""
import sqlite3,re,time,datetime as dt
from pathlib import Path
from memory_hub.core import provenance as _prov
TZ=dt.timezone(dt.timedelta(hours=8))
def reader(path):
    d=sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',uri=True,timeout=8)
    d.row_factory=sqlite3.Row;d.execute('pragma query_only=on')
    d.execute('pragma trusted_schema=off');d.execute('pragma temp_store=memory')
    d.execute('pragma cache_size=-4096');d.execute('begin')
    return d
def is_readonly(db)->bool:
    try:
        row=db.execute('pragma query_only').fetchone()
        return bool(row and row[0])
    except sqlite3.Error:
        return False
def cap(n,low,hi):return min(max(int(n),low),hi)
def fmt(ts):return dt.datetime.fromtimestamp(ts,TZ).strftime('%Y-%m-%d %H:%M') if ts else '?'
def preview(t,n):
    return t if len(t)<=n else t[:max(0,n-1)]+'…' if n>0 else ''
def select_hits(db,args,q,n,offset):
    cond=[];params=[]
    if args.get('source'):cond.append('c.source=?');params.append(args['source'])
    if not args.get('include_noise'):
        cols={r[1] for r in db.execute('pragma table_info(messages)')}
        if 'is_noise' in cols:cond.append('coalesce(m.is_noise,0)=0')
    if args.get('role'):
        if args['role'] not in ('user','assistant'):raise ValueError('role')
        cond.append('m.role=?');params.append(args['role'])
    for key,op,extra in [('from_date','>=',0),('to_date','<',86400)]:
        if args.get(key):
            v=dt.datetime.fromisoformat(str(args[key]))
            if v.tzinfo is None:v=v.replace(tzinfo=TZ)
            cond.append('m.created_at'+op+'?');params.append(v.timestamp()+extra)
    if q:
        if '\x00' in q or len(q)>1024:raise ValueError('query length')
        if len(q)>=3:
            cond.append("m.id in (SELECT rowid FROM messages_fts WHERE messages_fts MATCH ?)")
            params.append('"'+q.replace('"','""')+'"')
        else:
            if re.search('[a-zA-Z]',q):
                cond.append("m.body LIKE ? ESCAPE '!'");params.append('%'+q.replace('!','!!').replace('%','!%').replace('_','!_')+'%')
            else:
                cond.append("instr(m.body,?)>0");params.append(q)
    if not cond:raise ValueError('supply a query or filter')
    # Fetch large text only for the bounded, ordered result set.
    sql=("SELECT m.id FROM messages m JOIN conversations c ON c.id=m.conversation_id WHERE "
         +' AND '.join(cond)+" ORDER BY m.created_at DESC,m.id DESC LIMIT ? OFFSET ?")
    return [r[0] for r in db.execute(sql,(*params,n,offset))]
def search_exact(db,args):
    q=str(args.get('query') or '').strip()
    limit=cap(args.get('limit',10),1,50);offset=cap(args.get('offset',0),0,1000000)
    budget=cap(args.get('max_chars',3000),1,16000)
    ids=select_hits(db,args,q,limit+1,offset)
    if not ids:return preview('No matching available raw messages.',budget)
    lines=[];used=0
    mcols={r[1] for r in db.execute('pragma table_info(messages)')}
    prov_sel=",coalesce(m.provenance,'') provenance" if 'provenance' in mcols else ",'' provenance"
    for j,mid in enumerate(ids[:limit]):
        r=db.execute("""select m.id,m.seq,m.role,m.created_at,m.body,c.source,c.title,c.id cid"""+prov_sel+"""
        from messages m join conversations c on c.id=m.conversation_id where m.id=?""",(mid,)).fetchone()
        if not r:continue
        room=budget-used-(2 if lines else 0)
        if lines and room<175:break
        body=r['body'];idx=body.lower().find(q.lower()) if q else 0
        idx=max(0,idx)
        short=f"row={mid} seq={r['seq']} {r['role']} {r['source']}"
        if r['source']=='claude-code':
            short+=" provenance="+_prov.short_label(r['provenance'] or ('assistant' if r['role']=='assistant' else 'unknown'))
        head=f"[{short} {fmt(r['created_at'])} id={r['cid']}]"
        if len(head)+75>room:head=f'[{short}]'
        if len(head)+max(1,len(q))>room:head=''
        reserve=30 if j+1<len(ids) and room>=135 else 0
        left=max(0,room-len(head)-1-reserve)
        if lines and left<55:break
        take=min(left,max(450,min(len(q)+56,2048)))
        pos=max(0,idx-min(96,max(0,(take-len(q))//2)))
        part=body[pos:pos+take]
        msg=(head+'\n' if head else '')+part
        if len(msg)>room:msg=msg[:room]
        lines.append(msg)
        used+=len(msg)+(2 if len(lines)>1 else 0)
    txt='\n\n'.join(lines)
    if len(lines)<len(ids):txt+='\nMore results: offset='+str(offset+len(lines))
    return txt[:budget]
def read_original(db,args):
    row=int(args['row_id'])
    start=max(0,int(args.get('char_offset',0)))
    n=cap(args.get('max_chars',5000),1,16000)
    mcols={r[1] for r in db.execute('pragma table_info(messages)')}
    prov_sel=",coalesce(provenance,'') provenance" if 'provenance' in mcols else ",'' provenance"
    r=db.execute("""select conversation_id,seq,role,created_at,length(body) size,substr(body,?,?) part"""+prov_sel+"""
    from messages where id=?""",(start+1,n,row)).fetchone()
    if r is None:raise ValueError('unknown row')
    end=start+len(r['part'])
    out={
        'row_id':row,'conversation_id':r['conversation_id'],'seq':r['seq'],'role':r['role'],
        'date':fmt(r['created_at']),'char_offset':start,
        'next_offset':end if end<r['size'] else None,'total_chars':r['size'],'text':r['part'],
    }
    try:
        src=db.execute('select source from conversations where id=?',(r['conversation_id'],)).fetchone()
        src=src['source'] if src else ''
    except sqlite3.Error:
        src=''
    if src=='claude-code':
        pv=r['provenance'] or ('assistant' if r['role']=='assistant' else 'unknown')
        out['provenance']=pv
        out['provenance_label']=_prov.message_label(pv)
        out['personal_evidence']=(r['role']=='user' and pv=='human_explicit')
    return out
def drilldown_conversation(db,conversation_id,around_seq=None,window=2,max_chars=2500,include_noise=False):
    budget=cap(max_chars,1,16000)
    c=db.execute('select title,source,msg_count from conversations where id=?',(conversation_id,)).fetchone()
    if not c:return preview('Conversation not found',budget)
    params=[conversation_id];tail=''
    if around_seq is not None:
        window=cap(window,0,8)
        tail+=' and seq between ? and ?'
        params+=[max(0,around_seq-window),around_seq+window]
    if not include_noise:
        cols={r[1] for r in db.execute('pragma table_info(messages)')}
        if 'is_noise' in cols:tail+=' and coalesce(is_noise,0)=0'
    mcols={r[1] for r in db.execute('pragma table_info(messages)')}
    prov_sel=",coalesce(provenance,'') provenance" if 'provenance' in mcols else ",'' provenance"
    rows=db.execute(
        'select id,seq,role,created_at,substr(body,1,?) body'+prov_sel+' from messages '
        'where conversation_id=? '+tail+' order by seq,id limit 17',[budget+1,*params]).fetchall()
    head=preview(f"# {c['source']} · {c['title']} ({c['msg_count']})",min(110,budget//6))
    if c['source']=='claude-code':
        note=_prov.label_suffix(db,conversation_id,'claude-code')
        if note:head=(head+"\n"+note)[:budget]
    if not rows:return (head+'\nNo raw messages in requested range.')[:budget]
    focus=next((i for i,r in enumerate(rows) if r['seq']==around_seq),0)
    priority=sorted(range(len(rows)),key=lambda i:abs(focus-i))
    chunks={};space=budget-len(head)-1
    for i in priority:
        r=rows[i]
        if chunks and space<98:break
        tag=''
        if c['source']=='claude-code':
            pv=r['provenance'] or ('assistant' if r['role']=='assistant' else 'unknown')
            tag=' prov='+_prov.short_label(pv)
        meta=f"[row={r['id']} seq={r['seq']} {r['role']} {fmt(r['created_at'])}{tag}]\n"
        room=min(space-1,max(110,int(budget*.60))) if len(rows)>1 and i==focus else space-1
        block=preview(meta+r['body'],room)
        chunks[i]=block;space-=len(block)+1
    return (head+'\n'+'\n'.join(chunks[k] for k in sorted(chunks)))[:budget]
def finish_recall(db,q,out,source,wanted,include_raw,max_chars,include_noise=False):
    budget=cap(max_chars,1,6000);text='\n\n'.join(out)
    if q and (not out or include_raw or 'L3' in wanted):
        if text and ('L3' in wanted or include_raw):text=preview(text,budget//2)
        intro=('\n\n' if text else '')+'[L3 原文命中片段]\n'
        n=budget-len(text)-len(intro)
        if n>0:
            found=search_exact(db,dict(source=source,query=q,max_chars=n,limit=5,include_noise=include_noise))
            if not found.startswith('No matching'):text+=intro+found
    return preview(text or '未在当前可用记录中找到匹配。',budget)
def _cc_progress(db):
    """Expose aggregate progress only. A desktop upload is not a server scan."""
    import json
    try:
        row=db.execute("select updated_at,cursor_val from sync_cursors where source='claude-code'").fetchone()
        if not row:
            return None
        at=float(row[0])
        cursor=json.loads(row[1])
        if not isinstance(cursor,dict):
            return None
        files=pending=0
        for path_str,saved in cursor.items():
            path=Path(path_str)
            if not path.is_file():
                continue
            files+=1
            info=path.stat()
            saved=saved if isinstance(saved,dict) else {}
            if info.st_size and (saved.get('file_id')!=f'{info.st_dev}:{info.st_ino}'
                                or saved.get('offset')!=info.st_size):
                pending+=1
        return {'at':int(at),'age_s':int(time.time()-at),'files':files,'pending_files':pending}
    except (sqlite3.Error,OSError,TypeError,ValueError,AttributeError,OverflowError,RuntimeError):
        return None

def status(db):
    result=[{'source':r[0],'sessions':r[1],'messages':r[2],'latest_message':fmt(r[3]),'last_input_batch':fmt(r[4])}
            for r in db.execute("""select c.source,count(distinct c.id),count(m.id),max(m.created_at),max(h.ingested)
            from conversations c left join messages m on m.conversation_id=c.id left join hub_sources h on c.source=h.source
            group by c.source order by c.source""")]
    for item in result:
        if item['source']=='claude-code':
            item['collector']=_cc_progress(db)
    return result
