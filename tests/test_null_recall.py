import sqlite3
import unittest
from contextlib import closing
from memory_hub.core import hub_recall

class MissingDates(unittest.TestCase):
    def test_unknown_timestamp(self):
        with closing(sqlite3.connect(':memory:')) as db:
            db.row_factory=sqlite3.Row
            db.executescript("""
                CREATE TABLE conversations(id TEXT,source TEXT,title TEXT);
                CREATE TABLE messages(id INTEGER,conversation_id TEXT,seq INTEGER,created_at REAL,body TEXT,role TEXT,is_noise INTEGER);
                INSERT INTO conversations VALUES('1','chatgpt','测试');
                INSERT INTO messages VALUES(1,'1',1,NULL,'我想测试秘书功能','user',0);
                INSERT INTO messages VALUES(2,'1',2,1766000000,'我想了解秘书功能','user',0);
                INSERT INTO messages VALUES(3,'1',3,1600000000,'之前也问过秘书的事','user',0);
            """)
            # Equal keyword scores: known timestamps (newest first), then unknown date.
            hits=hub_recall.user_words(db,{'query':'秘书','context':0,'limit':15})['hits']
            self.assertEqual([x['row_id'] for x in hits],[2,3,1])
