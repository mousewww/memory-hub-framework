"""Tests for the optional read-only finance bridge."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE / "src"))

from memory_hub import hub_config  # noqa: E402
from memory_hub.managers import hub_finance  # noqa: E402
from memory_hub.server import mcp_server, tools_catalog  # noqa: E402


class FinanceBridgeTest(unittest.TestCase):
    def test_disabled_by_default(self):
        with mock.patch.object(hub_config, "FINANCE_BRIDGE_ENABLED", False):
            self.assertEqual(hub_finance.snapshot()["enabled"], False)
            self.assertEqual(hub_finance.render(), "")

    def test_aggregate_snapshot_from_file_and_render(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "snap.json"
            p.write_text(json.dumps({
                "source": "external-ledger", "version": 32, "at": "2026-01-02 09:00",
                "accounts": [{"id": "1"}, {"id": "2"}],
                "total_assets": 1234.5, "total_debt": 2345.67,
                "recent_changes": [{"topic": "示例账户分期", "major": True, "summary": "新增一笔分期"}],
            }, ensure_ascii=False), encoding="utf-8")
            with mock.patch.object(hub_config, "FINANCE_BRIDGE_ENABLED", True), \
                 mock.patch.object(hub_config, "FINANCE_SNAPSHOT_FILE", str(p)), \
                 mock.patch.object(hub_config, "FINANCE_SNAPSHOT_URL", ""):
                s = hub_finance.snapshot()
                self.assertTrue(s["available"])
                self.assertEqual(s["net"], -1111.17)
                self.assertEqual(s["account_count"], 2)
                text = hub_finance.render()
                self.assertIn("权威来源 external-ledger v32", text)
                self.assertIn("净资产：¥-1111.17", text)
                self.assertIn("非对话旧快照", text)

    def test_mcp_tool_gated_and_readonly(self):
        from memory_hub.core import hub_core
        from contextlib import closing

        with tempfile.TemporaryDirectory() as td:
            dbp = Path(td) / "f.db"
            with closing(hub_core.open_db(dbp)):
                pass
            with mock.patch.object(hub_config, "FINANCE_BRIDGE_ENABLED", False):
                res = mcp_server.handle_tool(dbp, "memory_finance_snapshot", {})
                d = json.loads(res["content"][0]["text"])
                self.assertEqual(d["snapshot"]["enabled"], False)
            names = [t["name"] for t in mcp_server.TOOLS]
            self.assertEqual(len(names), 15)
            self.assertNotIn("memory_finance_snapshot", names)
            self.assertNotIn("finance_record", names)
            finance = {t["name"] for t in tools_catalog.FINANCE_TOOLS}
            self.assertEqual(finance, {"finance_record", "memory_finance_snapshot"})

    def test_record_entry_disabled_by_default(self):
        with mock.patch.object(hub_config, "FINANCE_WRITE_ENABLED", False):
            res = hub_finance.record_entry({"amount_yuan": 9.90, "account": "示例账户"})
            self.assertEqual(res["disabled"], True)

    def test_record_entry_converts_cents_and_is_idempotent(self):
        payload = {"date": "2026-01-01", "amount_yuan": 9.90,
                   "account": "示例账户", "type": "支出", "category": "交通", "note": "地铁"}
        book = {"today": "2026-01-02", "accounts": [{"id": "a1", "name": "示例账户"}]}
        with mock.patch.object(hub_config, "FINANCE_WRITE_ENABLED", True), \
             mock.patch.object(hub_config, "FINANCE_API_URL", "https://ledger.test"), \
             mock.patch.object(hub_config, "FINANCE_AGENT_TOKEN", "agent-key"), \
             mock.patch.object(hub_finance, "_api_get", return_value=book), \
             mock.patch.object(hub_finance, "_api_post", return_value={"version": 33, "ids": [9]}) as post:
            r1 = hub_finance.record_entry(payload)
            r2 = hub_finance.record_entry(payload)
        self.assertTrue(r1["ok"])
        self.assertEqual(r1["requestId"], r2["requestId"])
        posted = post.call_args[0][2]
        self.assertEqual(posted["entry"]["amount"], 990)
        self.assertEqual(posted["entry"]["accountId"], "a1")
        self.assertEqual(posted["requestId"], r1["requestId"])

    def test_record_entry_rejects_bad_amount_and_account(self):
        with mock.patch.object(hub_config, "FINANCE_WRITE_ENABLED", True), \
             mock.patch.object(hub_config, "FINANCE_API_URL", "https://ledger.test"), \
             mock.patch.object(hub_config, "FINANCE_AGENT_TOKEN", "agent-key"), \
             mock.patch.object(hub_finance, "_api_get", return_value={"accounts": [{"id": "a1", "name": "示例账户"}]}), \
             mock.patch.object(hub_finance, "_api_post") as post:
            self.assertFalse(hub_finance.record_entry({"amount_yuan": 1.005, "account": "示例账户"})["ok"])
            self.assertFalse(hub_finance.record_entry({"amount_yuan": 10, "account": "不存在的账户"})["ok"])
            post.assert_not_called()


if __name__ == "__main__":
    unittest.main()
