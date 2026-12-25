"""Regression tests for CLI/pipeline entrypoints and read-only connection paths."""
import io
import json
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE / "src"))

from memory_hub import hub_schema  # noqa: E402
from memory_hub.core import fast_read, hub_feedback  # noqa: E402
from memory_hub.events import event_search  # noqa: E402
from memory_hub.llm import hub_llm, llm_distill  # noqa: E402
from memory_hub.managers import hub_profile  # noqa: E402
from memory_hub.pipeline import health_check  # noqa: E402
from memory_hub.server import cloud_server  # noqa: E402


class EntrypointTest(unittest.TestCase):
    @mock.patch("memory_hub.pipeline.health_check.shutil.disk_usage")
    def test_check_disk_uses_resolved_base_dir(self, disk_usage):
        disk_usage.return_value = SimpleNamespace(free=10 * 1024 ** 3)
        health_check.check_disk()
        self.assertEqual(disk_usage.call_args[0][0], hub_llm.hub_config.BASE_DIR)

        disk_usage.return_value = SimpleNamespace(free=0)
        with self.assertRaises(RuntimeError):
            health_check.check_disk()

    def test_event_search_main_resolves_llm_imports(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "events.db"
            db = sqlite3.connect(db_path)
            try:
                db.row_factory = sqlite3.Row
                hub_schema.ensure_schema(db)
                db.execute("insert into conversations(id, source, external_id, title) values(?, ?, ?, ?)",
                           ("cid:1", "synthetic", "ext:1", "sample"))
                db.commit()
            finally:
                db.close()

            stdout = io.StringIO()
            with mock.patch.object(sys, "argv", ["event_search", "--conversations", "cid:1",
                                                 "--db", str(db_path), "--backend", "api"]), \
                 mock.patch("memory_hub.llm.hub_llm.load_llm_env", return_value={"model": "m"}) as load_llm, \
                 mock.patch("memory_hub.events.event_search.build", return_value={"created": 0}) as build, \
                 mock.patch("sys.stdout", stdout):
                event_search.main()
            load_llm.assert_called_once()
            build.assert_called_once()
            self.assertEqual(json.loads(stdout.getvalue()), {"created": 0})

    def test_distill_one_reduces_oversized_note_groups(self):
        conv = {"id": "cid:1", "source": "synthetic", "title": "sample", "updated_at": time.time()}
        msgs = [("user", 1.0, "hello", "cid:1"), ("assistant", 2.0, "hi", "cid:1")]
        big_notes = [{"text": "x" * 1200, "quote": "hello"} for _ in range(50)]
        self.assertGreater(len(json.dumps(big_notes, ensure_ascii=False)), hub_llm.L2_MERGE_NOTE_LIMIT)

        prompts = []

        def fake_call(llm, system, prompt, **kwargs):
            prompts.append(system)
            if system == hub_llm.L2_GROUP_SYSTEM:
                return {"notes": [{"text": "group summary", "quote": "hello"}]}
            return {"summary": "merged", "quotes": [], "entities": [], "decisions": []}

        with mock.patch.object(hub_llm, "transcript_segments", return_value=["segment A", "segment B"]), \
             mock.patch("memory_hub.llm.llm_distill._segment_notes", return_value=big_notes), \
             mock.patch.object(hub_llm, "_call_json_retry", side_effect=fake_call), \
             mock.patch.object(hub_llm, "_clean_note", side_effect=lambda n: dict(n)), \
             mock.patch.object(hub_llm, "_normalize_l2", return_value=({}, 0)):
            out, invalid, segs = llm_distill._distill_one(conv, msgs, {"model": "m"})
        self.assertEqual((out, invalid, segs), ({}, 0, 2))
        self.assertIn(hub_llm.L2_GROUP_SYSTEM, prompts)
        self.assertIn(hub_llm.L2_MERGE_SYSTEM, prompts)

    def test_http_handler_sets_socket_timeout(self):
        self.assertEqual(cloud_server.Handler.timeout, cloud_server.REQUEST_TIMEOUT_S)
        self.assertGreater(cloud_server.REQUEST_TIMEOUT_S, 0)


class ReadOnlyConnectionTest(unittest.TestCase):
    def test_is_readonly_detects_reader_connection(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "ro.db"
            rw = sqlite3.connect(db_path)
            self.assertFalse(fast_read.is_readonly(rw))
            rw.close()
            ro = fast_read.reader(db_path)
            try:
                self.assertTrue(fast_read.is_readonly(ro))
            finally:
                ro.close()

    def test_read_paths_do_not_write_on_readonly_connection(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "ro.db"
            rw = sqlite3.connect(db_path)
            rw.row_factory = sqlite3.Row
            hub_schema.ensure_schema(rw)
            hub_feedback.ensure_schema(rw, commit=True)
            hub_profile.ensure_schema(rw)
            rw.commit()
            rw.close()

            ro = fast_read.reader(db_path)
            stderr = io.StringIO()
            try:
                with mock.patch("sys.stderr", stderr):
                    self.assertEqual(hub_feedback.load_rules(ro, "测试查询")["matched"], 0)
                    self.assertEqual(hub_profile.active_focus(ro), [])
                    self.assertEqual(hub_profile.default_context(ro),
                                     {"core_profile": "", "recent_focus": []})
                self.assertNotIn("OperationalError", stderr.getvalue())
            finally:
                ro.close()


if __name__ == "__main__":
    unittest.main()
