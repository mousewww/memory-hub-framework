"""Regression tests for Claude Code JSONL incremental sync (dialogue text only)."""
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE / "src"))

from memory_hub import hub_schema  # noqa: E402
from memory_hub.core import hub_ingest, source_adapters  # noqa: E402

cc_sync = source_adapters.load_module("examples/adapters/claude_code/cc_sync.py")


def _line(obj: dict) -> bytes:
    return (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")


class CcSyncTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)
        self.projects = self.root / "projects"
        self.projects.mkdir()
        self.db_path = self.root / "hub.db"
        raw = sqlite3.connect(self.db_path)
        hub_schema.ensure_schema(raw)
        raw.close()
        self.db = hub_ingest.connect(self.db_path)

    def tearDown(self):
        self.db.close()
        self.td.cleanup()

    def _write(self, name: str, records: list[dict], trailing: bytes = b"") -> Path:
        slug = self.projects / "C--Users-78262"
        slug.mkdir(parents=True, exist_ok=True)
        path = slug / name
        path.write_bytes(b"".join(_line(r) for r in records) + trailing)
        return path

    def test_indexes_only_human_text_and_assistant_text(self):
        self._write("session-a.jsonl", [
            {"type": "user", "uuid": "u1", "sessionId": "session-a",
             "timestamp": "2026-12-25T10:00:00Z",
             "message": {"role": "user", "content": [{"type": "text", "text": "帮我看下 sk-" + "A" * 24}]}},
            {"type": "user", "uuid": "t1", "sessionId": "session-a",
             "timestamp": "2026-12-25T10:00:01Z",
             "message": {"role": "user", "content": [{"type": "tool_result", "content": "secret tool output"}]}},
            {"type": "assistant", "uuid": "a1", "sessionId": "session-a",
             "timestamp": "2026-12-25T10:00:02Z",
             "message": {"role": "assistant", "content": [
                 {"type": "thinking", "thinking": "internal reasoning"},
                 {"type": "tool_use", "id": "toolu1", "name": "Bash", "input": {"command": "ls"}},
                 {"type": "text", "text": "已经处理好了"},
             ]}},
            {"type": "system", "uuid": "s1", "sessionId": "session-a", "subtype": "api_error"},
        ], trailing=b'{"type":"user","partial":')

        stats = cc_sync.run(projects=self.projects, db=self.db)
        self.assertEqual(stats["new_rows"], 2)
        rows = self.db.execute(
            "select external_id, role, body, created_at from messages where conversation_id=? order by seq",
            ("claude-code:session-a",),
        ).fetchall()
        self.assertEqual([r["external_id"] for r in rows], ["u1", "a1"])
        self.assertEqual([r["role"] for r in rows], ["user", "assistant"])
        self.assertIn("[REDACTED]", rows[0]["body"])
        self.assertEqual(rows[1]["body"], "已经处理好了")
        self.assertIsNotNone(rows[0]["created_at"])
        bodies = [r["body"] for r in self.db.execute("select body from messages").fetchall()]
        self.assertTrue(all("secret tool output" not in b for b in bodies))
        self.assertTrue(all("internal reasoning" not in b for b in bodies))

    def test_incremental_append_is_idempotent(self):
        path = self._write("session-b.jsonl", [
            {"type": "user", "uuid": "u1", "sessionId": "session-b",
             "timestamp": "2026-12-25T11:00:00Z",
             "message": {"role": "user", "content": "first"}},
        ])
        self.assertEqual(cc_sync.run(projects=self.projects, db=self.db)["new_rows"], 1)
        again = cc_sync.run(projects=self.projects, db=self.db)
        self.assertEqual(again["new_rows"], 0)
        self.assertEqual(again["files_synced"], 0)

        with path.open("ab") as fh:
            fh.write(_line({"type": "assistant", "uuid": "a1", "sessionId": "session-b",
                            "timestamp": "2026-12-25T11:00:05Z",
                            "message": {"role": "assistant", "content": "second"}}))
        self.assertEqual(cc_sync.run(projects=self.projects, db=self.db)["new_rows"], 1)
        count = self.db.execute("select count(*) from messages where conversation_id=?",
                                ("claude-code:session-b",)).fetchone()[0]
        self.assertEqual(count, 2)

    def test_same_size_rotation_and_unfinished_tail(self):
        rec = {"type": "user", "uuid": "m1", "sessionId": "same",
               "message": {"role": "user", "content": "one"}}
        path = self._write("same.jsonl", [rec])
        run = lambda: cc_sync.run(projects=self.projects, db=self.db)["new_rows"]
        self.assertEqual(run(), 1)
        self._write("same.jsonl", [dict(rec, uuid="m2")])
        self.assertEqual(run(), 1)
        raw = _line(dict(rec, uuid="m3"))
        with path.open("ab") as fh:
            fh.write(raw[:-3])
        self.assertEqual(run(), 0)
        with path.open("ab") as fh:
            fh.write(raw[-3:])
        self.assertEqual(run(), 1)
        self.assertEqual(run(), 0)

    def test_truncation_resyncs_without_duplicates(self):
        self._write("session-c.jsonl", [
            {"type": "user", "uuid": "u1", "sessionId": "session-c",
             "timestamp": "2026-12-25T12:00:00Z",
             "message": {"role": "user", "content": "original"}},
        ])
        cc_sync.run(projects=self.projects, db=self.db)
        self._write("session-c.jsonl", [
            {"type": "user", "uuid": "u1", "sessionId": "session-c",
             "timestamp": "2026-12-25T12:00:00Z",
             "message": {"role": "user", "content": "original"}},
            {"type": "assistant", "uuid": "a1", "sessionId": "session-c",
             "timestamp": "2026-12-25T12:00:01Z",
             "message": {"role": "assistant", "content": "reply"}},
        ])
        cc_sync.run(projects=self.projects, db=self.db)
        count = self.db.execute("select count(*) from messages where conversation_id=?",
                                ("claude-code:session-c",)).fetchone()[0]
        self.assertEqual(count, 2)


if __name__ == "__main__":
    unittest.main()
