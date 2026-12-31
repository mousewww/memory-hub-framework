import json, sqlite3, tempfile, time, unittest
from pathlib import Path
from unittest.mock import patch
from memory_hub.core.fast_read import _cc_progress

class CollectorProgressTests(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        p=patch('memory_hub.pipeline.cc_sync.projects_dir',return_value=self.root)
        p.start()
        self.addCleanup(p.stop)

    def test_no_cursor_legacy(self):
        self.assertIsNone(_cc_progress(self.db))

    def test_server_cursor_not_desktop_batch(self):
        f=self.root/'a'/'private.jsonl'
        f.parent.mkdir()
        f.write_bytes(b'{}\n')
        s=f.stat()
        cursor={str(f.resolve()):{'offset':3,'file_id':f'{s.st_dev}:{s.st_ino}'}}
        self.db.execute("create table sync_cursors(source,updated_at,cursor_val)")
        self.db.execute("insert into sync_cursors values('claude-code',?,?)",(time.time()-2000,json.dumps(cursor)))
        r=_cc_progress(self.db)
        self.assertGreaterEqual(r['age_s'],2000)
        self.assertEqual((r['files'],r['pending_files']),(1,0))
        self.assertNotIn('private',json.dumps(r))
        f.write_bytes(b'{}\n{}\n')
        self.assertEqual(_cc_progress(self.db)['pending_files'],1)
        self.db.execute("update sync_cursors set cursor_val='invalid'")
        self.assertIsNone(_cc_progress(self.db))
