"""Regression tests for issues found in external code review."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE / "src"))

from memory_hub import __version__, hub_config  # noqa: E402
from memory_hub.managers import hub_coord  # noqa: E402
from memory_hub.server import cloud_server  # noqa: E402


class ReviewFixTest(unittest.TestCase):
    def test_cli_secret_scan_and_growth_work(self):
        with tempfile.TemporaryDirectory() as td:
            env = os.environ.copy()
            env["MEMORY_HUB_DATA"] = td
            env["MEMORY_HUB_PROFILES"] = str(Path(td) / "profiles")
            env["PYTHONIOENCODING"] = "utf-8"
            for args in (["--init"], ["migrate"], ["secret-scan"], ["growth"], ["review"]):
                r = subprocess.run([sys.executable, str(BASE / "mh.py"), *args],
                                   cwd=str(BASE), env=env, capture_output=True, text=True, encoding="utf-8")
                self.assertEqual(r.returncode, 0, f"{args}: {r.stderr[:300]}")
            self.assertTrue((Path(td) / "profiles" / "growth_latest.md").is_file())

    def test_protocol_negotiation_and_version_consistency(self):
        self.assertEqual(cloud_server.SERVER_VERSION, __version__)
        self.assertEqual(cloud_server.negotiate_protocol("2025-03-26"), "2025-03-26")
        self.assertEqual(cloud_server.negotiate_protocol("1999-01-01"), cloud_server.SUPPORTED_PROTOCOLS[0])
        self.assertEqual(cloud_server.safe_error(RuntimeError("SELECT * FROM messages WHERE body='secret'")),
                         "request failed")

    def test_schema_strict_failure(self):
        from memory_hub import hub_schema

        with mock.patch.object(hub_schema, "DECLARATIONS", [("nonexistent.module", "SCHEMA")]):
            import sqlite3
            c = sqlite3.connect(":memory:")
            try:
                with self.assertRaises(RuntimeError):
                    hub_schema.ensure_schema(c)
            finally:
                c.close()

    def test_finance_exact_account_and_validation(self):
        from memory_hub.managers import hub_finance

        book = {"today": "2026-12-25", "accounts": [{"id": "a1", "name": "示例账户"}]}
        with mock.patch.object(hub_finance, "_api_get", return_value=book), \
             mock.patch.object(hub_finance, "_api_post") as post:
            with mock.patch.object(hub_config, "FINANCE_WRITE_ENABLED", True), \
                 mock.patch.object(hub_config, "FINANCE_API_URL", "https://offline.test"), \
                 mock.patch.object(hub_config, "FINANCE_AGENT_TOKEN", "k"):
                self.assertFalse(hub_finance.record_entry(
                    {"amount_yuan": 1, "account": "示例", "type": "支出", "category": "交通"})["ok"])
                self.assertFalse(hub_finance.record_entry(
                    {"amount_yuan": 1, "account": "示例账户", "type": "无效", "category": "交通"})["ok"])
                self.assertFalse(hub_finance.record_entry(
                    {"amount_yuan": 1, "account": "示例账户", "type": "支出", "category": "交通",
                     "date": "2099-01-01"})["ok"])
                post.assert_not_called()

    def test_coord_release_only_clears_own_owner(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            lock = root / ".coord.lock"
            owner = root / ".coord.owner"
            with mock.patch.object(hub_config, "COORD_LOCK", lock), \
                 mock.patch.object(hub_config, "COORD_OWNER", owner), \
                 mock.patch.object(hub_config, "DB_PATH", root / "hub.db"):
                owner.write_text(json.dumps({"owner": "A2"}), encoding="utf-8")
                hub_coord._clear_owner("A1")
                self.assertEqual(json.loads(owner.read_text("utf-8"))["owner"], "A2")
                hub_coord._clear_owner("A2")
                self.assertFalse(owner.exists())


if __name__ == "__main__":
    unittest.main()
