"""Regression tests: silent exception swallowing is gone, critical paths fail loudly."""
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE / "src"))

from memory_hub import hub_config  # noqa: E402
from memory_hub.core import hub_errors  # noqa: E402
from memory_hub.managers import hub_critic, hub_review, hub_writeback  # noqa: E402


class ErrorHandlingTest(unittest.TestCase):
    def test_no_swallowed_exceptions_outside_reporter(self):
        src = BASE / "src" / "memory_hub"
        pat = re.compile(r"except\s+Exception\s*:\s*pass|except\s+Exception\s*:\s*\n\s*pass")
        offenders = []
        for f in src.rglob("*.py"):
            if f.name == "hub_errors.py":
                continue
            if pat.search(f.read_text("utf-8")):
                offenders.append(str(f.relative_to(src)))
        self.assertEqual(offenders, [], f"silent exception swallowing in {offenders}")

    def test_alert_writes_durable_log(self):
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(hub_config, "ALERT_LOG", Path(td) / "alerts.log"):
                hub_errors.alert("test.tag", RuntimeError("boom"))
                text = (Path(td) / "alerts.log").read_text("utf-8")
                self.assertIn("[memory-hub:test.tag] RuntimeError: boom", text)
                self.assertEqual(text.count("RuntimeError: boom"), 2)

    def test_writeback_confirm_failure_propagates(self):
        item = {"kind": "profile_review", "proposition": "p", "quotes": []}
        with mock.patch("memory_hub.managers.hub_profile.ensure_schema",
                        side_effect=RuntimeError("schema down")):
            with self.assertRaises(RuntimeError):
                hub_writeback.apply_decision(mock.MagicMock(), item, "confirm")

    def test_review_answer_writeback_failure_propagates(self):
        import sqlite3

        c = sqlite3.connect(":memory:")
        c.row_factory = sqlite3.Row
        try:
            hub_review.ensure_schema(c)
            c.execute("insert into pending_confirmations(kind,proposition,status,created_at) "
                      "values('profile_review','p','pending',0)")
            item_id = c.execute("select last_insert_rowid()").fetchone()[0]
            with mock.patch("memory_hub.managers.hub_writeback.apply_decision",
                            side_effect=RuntimeError("write failed")):
                with self.assertRaises(RuntimeError):
                    hub_review.answer(c, item_id, "confirm")
        finally:
            c.close()

    def test_critic_high_confidence_write_failure_propagates(self):
        item = {"proposition": "p", "quotes": []}
        with mock.patch("memory_hub.managers.hub_critic.gather_evidence",
                        return_value={"support": [{"seq": 1, "quote": "q"}], "contradict": []}), \
             mock.patch("memory_hub.managers.hub_writeback.apply_decision",
                        side_effect=RuntimeError("write failed")):
            with self.assertRaises(RuntimeError):
                hub_critic._apply_high_confidence(mock.MagicMock(), item, "confirm", {"support": []})


if __name__ == "__main__":
    unittest.main()
