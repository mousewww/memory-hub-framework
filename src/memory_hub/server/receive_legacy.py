#!/usr/bin/env python3
"""Restricted SSH receiver for dialogue snapshots; no arbitrary commands."""
import hashlib, json, os, shutil, sqlite3, subprocess, sys, tempfile, zipfile
from contextlib import closing
from memory_hub import hub_config
from pathlib import Path
BASE=hub_config.SRC_DIR
INBOX=hub_config.INBOX_DIR
NAMES={
    "chat-history.sqlite3": {
        "conversations": {'updated_at', 'id', 'title'},
        "messages": {'body', 'role', 'message_id', 'conversation_id', 'sent_at'},
    },
    "omnihist.db": {
        "conversation": {'id', 'created_at', 'external_id', 'source', 'updated_at', 'title'},
        "message": {'role', 'kind', 'conversation_id', 'created_at', 'text', 'external_id', 'seq'},
    },
}
MAX=512*1024*1024
def main():
    if os.environ.get('SSH_ORIGINAL_COMMAND','') not in ('','memory-hub-upload'):
        raise ValueError('Only memory-hub-upload is allowed')
    with tempfile.TemporaryDirectory(dir=INBOX,prefix='.upload-') as tmp:
        t=Path(tmp); archive=t/'snapshot.zip'
        with archive.open('wb') as f:
            total=0
            while True:
                chunk=sys.stdin.buffer.read(1024*1024)
                if not chunk: break
                total+=len(chunk)
                if total>MAX: raise ValueError('Archive too large')
                f.write(chunk)
        with zipfile.ZipFile(archive) as z:
            entries=z.infolist()
            if len(entries)!=len(NAMES) or {x.filename for x in entries}!=set(NAMES): raise ValueError('Unexpected archive members')
            if sum(x.file_size for x in entries)>MAX: raise ValueError('Uncompressed archive too large')
            for x in entries:
                with z.open(x) as src, (t/x.filename).open('wb') as dst: shutil.copyfileobj(src,dst)
        for name,schema in NAMES.items():
            p=t/name
            with closing(sqlite3.connect(p.as_uri()+'?mode=ro',uri=True)) as c:
                c.execute('PRAGMA trusted_schema=OFF')
                if c.execute('PRAGMA quick_check').fetchone()[0]!='ok':raise ValueError('Invalid DB: '+name)
                for table,cols in schema.items():
                    typ=c.execute('SELECT type FROM sqlite_master WHERE name=?',(table,)).fetchone()
                    existing = {r[1] for r in c.execute('PRAGMA table_info('+table+')')}
                    if not typ or typ[0]!='table' or not cols.issubset(existing):
                        raise ValueError('Unexpected schema: '+name)
        with hub_config.file_lock(hub_config.LOCK_PATH):
            # Do not replace a good snapshot with an empty placeholder.
            nonempty=[]
            for name,table in [('omnihist.db','message'),('chat-history.sqlite3','messages')]:
                with closing(sqlite3.connect((t/name).as_uri()+'?mode=ro',uri=True)) as check:
                    check.execute('pragma trusted_schema=off')
                    if check.execute('select exists(select 1 from '+table+')').fetchone()[0]:
                        nonempty.append(name)
            if not nonempty:raise ValueError('empty batch')
            for name in nonempty:
                os.chmod(t/name,0o600)
                os.replace(t/name,INBOX/name)
            if len(nonempty)<2:print(json.dumps({"skipped_empty":sorted(set(NAMES)-set(nonempty))}))
            subprocess.run(hub_config.module_cmd('memory_hub.pipeline.sync_cloud'),
                           cwd=str(hub_config.BASE_DIR), env=hub_config.subprocess_env(),
                           check=True, timeout=240)
        with archive.open('rb') as stream:
            digest = (hashlib.file_digest(stream, 'sha256').hexdigest() if hasattr(hashlib, 'file_digest')
                      else hashlib.sha256(stream.read()).hexdigest())
        print(json.dumps({'ok': True, 'archive_bytes': total, 'sha256': digest}))
if __name__=='__main__':
    main()
