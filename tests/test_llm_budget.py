"""Tests for per-role LLM budget and API model fallback."""
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE / "src"))

from memory_hub import hub_config  # noqa: E402
from memory_hub.llm import budget, hub_llm  # noqa: E402


class BudgetTest(unittest.TestCase):
    def test_allow_record_and_report(self):
        with tempfile.TemporaryDirectory() as td:
            c = sqlite3.connect(str(Path(td) / "b.db"))
            try:
                self.assertTrue(budget.allow(c, "l2"))
                budget.record(c, "l2", "m1", 120)
                budget.record(c, "l2", "m1", 80)
                self.assertEqual(budget.used_today(c, "l2"), 2)
                with mock.patch.object(budget, "role_limit", side_effect=lambda r: 2 if r == "l2" else 0):
                    self.assertFalse(budget.allow(c, "l2"))
                    self.assertEqual(budget.usage_report(c)["roles"][0]["limit"], 2)
                with mock.patch.object(budget, "role_limit", side_effect=lambda r: 3 if r == "l2" else 0):
                    self.assertTrue(budget.allow(c, "l2"))
            finally:
                c.close()

    def test_call_llm_rotates_to_fallback_on_402(self):
        import io
        import urllib.error

        calls = []

        class Resp:
            def read(self):
                return json.dumps({"choices": [{"message": {"content": '{"ok":true}'}}]}).encode()
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        def fake_urlopen(req, timeout=30):
            model = json.loads(req.data.decode())["model"]
            calls.append(model)
            if model == "primary":
                raise urllib.error.HTTPError(req.full_url, 402, "Payment Required", {},
                                             io.BytesIO(b'{"error":"empty balance"}'))
            return Resp()

        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(hub_config, "DB_PATH", Path(td) / "hub.db"), \
             mock.patch("memory_hub.llm.hub_llm.urllib.request.urlopen", side_effect=fake_urlopen):
            llm = {"backend": "api", "base": "https://example.test/v1", "key": "k",
                   "model": "primary", "fallback_models": ["backup"], "role": "l2"}
            out = hub_llm.call_llm(llm, "SYS", "USR")
        self.assertEqual(out, '{"ok":true}')
        self.assertEqual(calls, ["primary", "backup"])

    def test_call_llm_blocks_when_budget_exceeded(self):
        with tempfile.TemporaryDirectory() as td:
            dbp = Path(td) / "hub.db"
            c = sqlite3.connect(str(dbp))
            try:
                budget.ensure_schema(c, commit=True)
                budget.record(c, "critic", "m1", 10)
            finally:
                c.close()
            with mock.patch.object(hub_config, "DB_PATH", dbp), \
                 mock.patch.object(budget, "role_limit", side_effect=lambda r: 1 if r == "critic" else 0):
                llm = {"backend": "api", "base": "https://example.test/v1", "key": "k",
                       "model": "m1", "role": "critic"}
                with self.assertRaises(RuntimeError) as ctx:
                    hub_llm.call_llm(llm, "SYS", "USR")
                self.assertIn("budget exceeded", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
