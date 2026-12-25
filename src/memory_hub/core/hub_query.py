"""Read-only private CLI. One JSON object, or up to 16 objects via stdin. No HTTP or LLM."""
import sys,json,contextlib
from pathlib import Path
from memory_hub import hub_config
from memory_hub.core.fast_read import reader,read_original,status,search_exact,drilldown_conversation
from memory_hub.core.hub_facade import recall_memory
BASE=Path(__file__).resolve().parent
def query(db,r):
    if not isinstance(r,dict):raise ValueError('object expected')
    op=r.get('op','search')
    if op=='status':return status(db)
    if op=='read':return read_original(db,r)
    if op=='search':
        return search_exact(db,{**r,'query':r.get('query') or r.get('q','')})
    if op=='around':
        if 'row_id' in r:
            row=db.execute('select conversation_id,seq from messages where id=?',(int(r['row_id']),)).fetchone()
            if not row:raise ValueError('row')
            cid,seq=row
        else:cid=r['conversation_id'];seq=int(r['seq'])
        return drilldown_conversation(db,cid,seq,int(r.get('window',2)),int(r.get('max_chars',3000)))
    if op=='recall':
        return recall_memory(db,str(r.get('query') or r.get('q','')),max_chars=int(r.get('max_chars',1500)),source=r.get('source'),include_raw=True)
    raise ValueError('operation')
def main():
    obj=json.loads(sys.stdin.buffer.read(65537))
    data=obj if isinstance(obj,list) else [obj]
    if not 1<=len(data)<=16:raise ValueError('batch size')
    with contextlib.closing(reader(hub_config.DB_PATH)) as db:
        results=[query(db,r) for r in data]
    print(json.dumps(results if isinstance(obj,list) else results[0],ensure_ascii=False))
if __name__=='__main__':main()
