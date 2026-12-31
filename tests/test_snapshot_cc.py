"""Offline tests for the MH2D Claude Code uploader."""
import gzip
import hashlib
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE / "src"))

from memory_hub import hub_schema  # noqa: E402
from memory_hub.core import source_adapters  # noqa: E402

snapshot_cc = source_adapters.load_module("examples/adapters/claude_code/snapshot_cc.py")


class SnapshotCcTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.db_path = Path(self.td.name) / "hub.db"
        db = sqlite3.connect(self.db_path)
        db.row_factory = sqlite3.Row
        hub_schema.ensure_schema(db)
        for src, ext in (("claude-code", "s1"), ("chatgpt", "c1")):
            cid = f"{src}:{ext}"
            db.execute("insert into conversations(id,source,external_id,title) values(?,?,?,?)",
                       (cid, src, ext, "sample"))
            for i, (role, body) in enumerate([("user", "hello"), ("assistant", "reply")]):
                db.execute("insert into messages(conversation_id,external_id,seq,role,created_at,body) "
                           "values(?,?,?,?,?,?)", (cid, f"{ext}:{i}", i, role, 1700000000.0 + i, body))
        db.commit()
        db.close()

    def tearDown(self):
        self.td.cleanup()

    def test_build_payload_includes_only_claude_code(self):
        payload = snapshot_cc.build_payload(self.db_path)
        self.assertEqual(payload["v"], 2)
        self.assertEqual(len(payload["conversations"]), 1)
        conv = payload["conversations"][0]
        self.assertEqual(conv[:2], ["claude-code", "s1"])
        self.assertEqual([m[2] for m in conv[5]], ["user", "assistant"])
        self.assertEqual([m[4] for m in conv[5]], ["hello", "reply"])

    def test_encode_is_deterministic_and_matches_sha(self):
        payload = snapshot_cc.build_payload(self.db_path)
        body, sha = snapshot_cc.encode(payload)
        self.assertEqual(sha, hashlib.sha256(body).hexdigest())
        self.assertEqual(snapshot_cc.encode(payload)[1], sha)
        with gzip.GzipFile(fileobj=io.BytesIO(body)) as gz:
            self.assertEqual(json.loads(gz.read()), payload)

    def test_upload_sends_mh2d_frame_and_checks_sha(self):
        payload = snapshot_cc.build_payload(self.db_path)
        _, sha = snapshot_cc.encode(payload)

        def fake_run(cmd, input, capture_output, timeout):
            self.assertEqual(cmd[-1], "memory-hub-upload")
            self.assertTrue(input.startswith(snapshot_cc.HEADER))
            self.assertEqual(hashlib.sha256(input[len(snapshot_cc.HEADER):]).hexdigest(), sha)
            return mock.Mock(returncode=0,
                             stdout=json.dumps({"ok": True, "sha256": sha, "stats": {"new_rows": 2}}).encode(),
                             stderr=b"")

        with mock.patch.object(snapshot_cc.subprocess, "run", side_effect=fake_run):
            res = snapshot_cc.upload(payload, host="example.test", key="/tmp/fake_key")
        self.assertEqual(res["stats"], {"new_rows": 2})
        with self.assertRaises(ValueError):
            snapshot_cc.upload(payload, host="", key="")


if __name__ == "__main__":
    unittest.main()
