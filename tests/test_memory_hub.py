"""Stdlib regression tests for Memory Hub. Run from the project root:

    python3 -m unittest discover -s tests -v

Every test works on throw-away databases in a temporary directory; the
production hot-memory.db is never opened for writing.
"""
import json
import sqlite3
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE / "src"))

from memory_hub.core import hub_ingest  # noqa: E402
from memory_hub.server import mcp_server  # noqa: E402
from memory_hub.core import hub_facade as memory_hub  # noqa: E402
from memory_hub.core import memory_tree  # noqa: E402
from memory_hub.pipeline import secret_scan  # noqa: E402
from memory_hub.core.fast_read import reader  # noqa: E402


def make_db(dirpath: Path) -> Path:
    p = dirpath / "test.db"
    db = memory_hub.open_db(p)
    db.close()
    return p


class QueryTermsTest(unittest.TestCase):
    def test_stop_phrases_removed(self):
        terms = memory_hub.query_terms("帮我回忆一下换工作的过程")
        self.assertIn("换工作", terms)
        self.assertNotIn("帮我", terms)
        self.assertNotIn("回忆", terms)

    def test_synonyms_expanded(self):
        terms = memory_hub.query_terms("离职")
        self.assertIn("辞职", terms)
        self.assertIn("求职", terms)

    def test_ascii_terms(self):
        terms = memory_hub.query_terms("N8N WhatsApp workflow")
        self.assertIn("n8n", terms)
        self.assertIn("whatsapp", terms)

    def test_empty(self):
        self.assertEqual(memory_hub.query_terms("  "), [])

    def test_ordered_longest_first(self):
        terms = memory_hub.query_terms("记忆管理")
        self.assertEqual(terms, sorted(terms, key=lambda t: (-len(t), t)))

    def test_fts_escape(self):
        self.assertEqual(memory_hub.fts_escape('a"b'), '"a""b"')


class NormTsTest(unittest.TestCase):
    def test_seconds(self):
        self.assertEqual(memory_hub.norm_ts(1700000000), 1700000000)

    def test_millis(self):
        self.assertEqual(memory_hub.norm_ts(1700000000000), 1700000000)

    def test_invalid(self):
        for v in (None, "", "abc", 0, -5):
            self.assertIsNone(memory_hub.norm_ts(v))


class IngestValidationTest(unittest.TestCase):
    def test_valid_id(self):
        self.assertEqual(hub_ingest.valid_id("abc"), "abc")
        for bad in ("", "x" * 769, "a\x00b", 5):
            with self.assertRaises(ValueError):
                hub_ingest.valid_id(bad)

    def test_ts(self):
        self.assertIsNone(hub_ingest.ts(None))
        self.assertEqual(hub_ingest.ts(1700000000), 1700000000)
        for bad in (0, -1, 32503680001):
            with self.assertRaises(ValueError):
                hub_ingest.ts(bad)

    def _batch(self, body="hello", mid="m1"):
        return {
            "v": 2,
            "parent": "",
            "conversations": [
                ["codex", "conv1", "t", None, None, [[mid, 0, "user", None, body]]]
            ],
            "coverage": {"codex": [1, 1700000000]},
        }

    def test_ingest_and_replay(self):
        with tempfile.TemporaryDirectory() as td:
            p = make_db(Path(td))
            stats = hub_ingest.ingest_batch(self._batch(), "b1", p)
            self.assertEqual(stats["new_rows"], 1)
            self.assertEqual(stats["new_sessions"], 1)
            replay = hub_ingest.ingest_batch(self._batch(), "b1", p)
            self.assertTrue(replay.get("replay"))
            bad = self._batch(body="changed")
            bad["parent"] = "nope"
            with self.assertRaises(ValueError):
                hub_ingest.ingest_batch(bad, "b2", p)

    def test_conflict_is_preserved(self):
        with tempfile.TemporaryDirectory() as td:
            p = make_db(Path(td))
            hub_ingest.ingest_batch(self._batch(body="v1"), "b1", p)
            stats = hub_ingest.ingest_batch(self._batch(body="v2"), "b2", p)
            self.assertEqual(stats["conflicts"], 1)
            self.assertEqual(stats["new_conflicts"], 1)
            with closing(hub_ingest.connect(p)) as db:
                self.assertEqual(db.execute("select body from messages").fetchone()["body"], "v1")
                reviews = dict(db.execute("select review, count(*) from hub_versions group by review"))
                self.assertEqual(reviews, {"baseline": 1, "pending": 1})

    def test_rejects_bad_source(self):
        with tempfile.TemporaryDirectory() as td:
            p = make_db(Path(td))
            bad = self._batch()
            bad["conversations"][0][0] = "evil"
            with self.assertRaises(ValueError):
                hub_ingest.ingest_batch(bad, "b1", p)

    def test_rejects_wrong_version(self):
        with tempfile.TemporaryDirectory() as td:
            p = make_db(Path(td))
            bad = self._batch()
            bad["v"] = 1
            with self.assertRaises(ValueError):
                hub_ingest.ingest_batch(bad, "b1", p)


class ReaderTest(unittest.TestCase):
    def test_reader_is_read_only(self):
        with tempfile.TemporaryDirectory() as td, closing(reader(make_db(Path(td)))) as db:
            with self.assertRaises(sqlite3.OperationalError):
                db.execute(
                    "insert into l0_profile(key,category,content,updated_at) values('x','p','c',0)"
                )


class McpToolsTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.db = make_db(Path(self.td.name))

    def tearDown(self):
        self.td.cleanup()

    def call(self, name, args):
        return mcp_server.handle_tool(self.db, name, args)

    def text(self, name, args):
        return self.call(name, args)["content"][0]["text"]

    def test_state_set_and_history(self):
        self.text("memory_state_set", {"domain": "career", "key": "style", "value": "A"})
        current = json.loads(self.text("memory_state", {}))
        self.assertEqual([r["value"] for r in current], ["A"])
        self.assertIsNone(current[0]["valid_to"])
        time.sleep(0.01)
        self.text("memory_state_set", {"domain": "career", "key": "style", "value": "B"})
        current = json.loads(self.text("memory_state", {}))
        self.assertEqual([r["value"] for r in current], ["B"])
        history = json.loads(self.text("memory_state", {"include_history": True}))
        self.assertEqual(len(history), 2)
        self.assertEqual(sum(1 for r in history if r["valid_to"] is None), 1)

    def test_state_validation(self):
        with self.assertRaises(ValueError):
            self.text("memory_state_set", {"domain": "", "key": "k", "value": "v"})
        with self.assertRaises(ValueError):
            self.text("memory_state_set", {"domain": "d", "key": "k", "value": "v", "confidence": "certain"})

    def test_save_requires_expected_revision_for_existing_key(self):
        self.assertIn("Saved to L1", self.text("memory_save", {"layer": "L1", "title": "t", "content": "c", "key": "k1"}))
        with self.assertRaises(ValueError):
            self.text("memory_save", {"layer": "L1", "title": "t2", "content": "c2", "key": "k1"})
        with closing(hub_ingest.connect(self.db)) as db:
            rev = db.execute("select updated_at from l1_topics where id='k1'").fetchone()[0]
        self.text("memory_save", {"layer": "L1", "title": "t2", "content": "c2", "key": "k1", "expected_updated_at": rev})

    def test_recall_finds_saved_note(self):
        self.text("memory_save", {"layer": "L1", "title": "羽毛球训练", "content": "反手高远球练习", "key": "badminton"})
        self.assertIn("反手高远球", self.text("memory_recall", {"query": "羽毛球", "layers": "L1"}))

    def test_tree_build_from_saved_note(self):
        self.text("memory_save", {"layer": "L2", "title": "投资笔记", "content": "买入沪深300"})
        with closing(hub_ingest.connect(self.db)) as db:
            stats = memory_tree.build(db)
            db.commit()
        self.assertGreaterEqual(stats["leaves"], 1)
        self.assertGreaterEqual(stats["clusters"], 1)
        self.assertGreaterEqual(stats["domains"], 1)


class TreeChunkTest(unittest.TestCase):
    def test_chunk_hash_stable(self):
        rows = [{"seq": 0, "role": "user", "body": "hi"}, {"seq": 1, "role": "assistant", "body": "yo"}]
        a = memory_tree.chunk_content_hash(rows)
        self.assertEqual(a, memory_tree.chunk_content_hash(list(rows)))
        changed = [dict(r) for r in rows]
        changed[1]["body"] = "changed"
        self.assertNotEqual(a, memory_tree.chunk_content_hash(changed))


class SecretScanTest(unittest.TestCase):
    def test_scan_counts_without_exposing(self):
        with tempfile.TemporaryDirectory() as td:
            p = make_db(Path(td))
            with closing(hub_ingest.connect(p)) as db:
                db.execute("insert into conversations(id,source,external_id,title) values('codex:c1','codex','c1','t')")
                db.execute(
                    "insert into messages(conversation_id,external_id,seq,role,body) "
                    "values('codex:c1','m1',0,'user','key sk-abcdefghijklmnopqrstuvwx1234')"
                )
                db.commit()
            res = secret_scan.scan(p)
            self.assertEqual(res["openai_style_key"]["messages"], 1)
            self.assertNotIn("sk-abc", json.dumps(res))


if __name__ == "__main__":
    unittest.main()
