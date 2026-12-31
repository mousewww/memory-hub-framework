"""Framed delta import and authenticated MCP relay, over the existing SSH forced command."""
import os,sys,time,json,sqlite3,io,gzip,hashlib,http.client,contextlib
from memory_hub import hub_config
from memory_hub.core.hub_ingest import ingest_batch
MAX=128*1024*1024
def relay(raw):
    from signal import alarm
    # A relay session carries no server credential. The desktop must supply its own bearer.
    while True:
        alarm(900)
        line=raw.readline(1048577)
        alarm(0)
        if not line:return
        if len(line)>1048576:raise ValueError('frame')
        item=json.loads(line)
        req=item['request']
        method=req.get('method')
        if method not in ('initialize','ping','tools/list','tools/call'):raise ValueError('method')
        params=req.get('params') or {}
        if method=='tools/call':
            # Writes reachable without a human in front of the server are limited
            # to new notes; state changes and edits must stay local.
            allowed=set(hub_config.ALLOWED_RELAY_TOOLS)
            if params.get('name') not in allowed:
                print(json.dumps({'jsonrpc':'2.0','id':req.get('id'),'error':{'code':-32602,'message':'Tool not allowed from this client'}}),flush=True)
                continue
            if params.get('name')=='memory_save':
                a=params.get('arguments') or {}
                if a.get('key') or str(a.get('layer','L1')).upper() not in ('L1','L2'):
                    print(json.dumps({
                        'jsonrpc':'2.0','id':req.get('id'),
                        'error':{'code':-32602,'message':'Only new L1/L2 notes can be submitted from this client'}
                    }),flush=True)
                    continue
        host = '127.0.0.1' if hub_config.HOST in ('0.0.0.0', '::') else hub_config.HOST
        cn=http.client.HTTPConnection(host,hub_config.PORT,timeout=20)
        try:
            cn.request('POST','/mcp',
                       body=json.dumps(req,ensure_ascii=False).encode(),
                       headers={'Content-Type':'application/json',
                                'Authorization':'Bearer '+item['token']})
            r=cn.getresponse()
            if r.status!=200:raise ValueError('authorization or relay')
            data=json.loads(r.read(4194304))
            if method=='tools/list' and isinstance(data.get('result'),dict):
                allowed=set(hub_config.ALLOWED_RELAY_TOOLS)
                catalog=data['result']
                catalog['tools']=[tool for tool in catalog.get('tools',[]) if isinstance(tool,dict) and tool.get('name') in allowed]
            print(json.dumps(data,ensure_ascii=False,separators=(',',':')),flush=True)
        finally:cn.close()
def receive():
    if os.environ.get('SSH_ORIGINAL_COMMAND','') not in ('','memory-hub-upload'):raise ValueError('command')
    raw=sys.stdin.buffer
    hdr=raw.peek(5)
    if hdr.startswith(b'MH2Q'):
        if raw.readline(8)!=b'MH2Q\n':raise ValueError('header')
        relay(raw);return
    if hdr.startswith(b'MH2D'):
        if raw.readline(8)!=b'MH2D\n':raise ValueError('header')
        body=raw.read(MAX+1)
        if len(body)>MAX:raise ValueError('too large')
        sha=hashlib.sha256(body).hexdigest()
        with gzip.GzipFile(fileobj=io.BytesIO(body)) as gz:
            buf=gz.read(MAX+1)
            if len(buf)>MAX:raise ValueError('too large')
        payload=json.loads(buf)
        del buf
        with hub_config.file_lock(hub_config.LOCK_PATH):
            stats=ingest_batch(payload,sha)
        print(json.dumps({'ok':True,'sha256':sha,'stats':stats}),flush=True)
        if not stats.get('replay') and any(
                int(stats.get(k) or 0)>0 for k in ('new_rows','new_sessions','new_conflicts','changed_sessions')):
            from memory_hub.managers import hub_wake
            hub_wake.on_ingest(stats, reason='snapshot')
        return
    if hdr.startswith(b'PK'):
        from memory_hub.server.receive_legacy import main
        main();return
    raise ValueError('format')
if __name__=='__main__':
    try:receive()
    except Exception as exc:
        print('Rejected:',type(exc).__name__,file=sys.stderr);sys.exit(1)
