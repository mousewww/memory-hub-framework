"""Public transport and finance contracts, no real ledger or network."""
import io
import json
import signal
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from memory_hub import hub_config
from memory_hub.managers import hub_finance as fin
from memory_hub.server import tools_catalog, receive_snapshot


class BridgeTests(unittest.TestCase):
    def test_amount_contract(self):
        for amt, cents in [("0.29", 29), (1.10, 110), ("19.90", 1990), (1.99, 199), ("9999999999.99", 999999999999)]:
            self.assertEqual(fin._cents(amt), cents)
        for bad in (True, False, "nan", "Infinity", "1e2", "1.005", "0.000", -1, 0, 0.1 + 0.2, "10000000000"):
            with self.assertRaises(ValueError):
                fin._cents(bad)

    def test_read_and_write_gates_are_independent(self):
        def names():
            return {t["name"] for t in tools_catalog.available_tools()}
        with mock.patch.multiple(hub_config, FINANCE_BRIDGE_ENABLED=False, FINANCE_WRITE_ENABLED=False):
            self.assertFalse({"finance_record", "memory_finance_snapshot"} & names())
            self.assertTrue(fin.record_entry({})["disabled"])
        with mock.patch.multiple(hub_config, FINANCE_BRIDGE_ENABLED=True, FINANCE_SNAPSHOT_FILE="",
                                 FINANCE_SNAPSHOT_URL="", FINANCE_WRITE_ENABLED=True, FINANCE_AGENT_TOKEN=""):
            self.assertNotIn("finance_record", names())
            self.assertNotIn("memory_finance_snapshot", names())
            self.assertIn("当前金额未知", fin.render())
            with mock.patch.object(fin, "_load_raw", return_value={"total_debt": 1}):
                self.assertIsNone(fin.snapshot()["net"])

    def test_mh2q_relay_lists_only_callable_tools(self):
        data = io.BytesIO()
        for i, (m, p) in enumerate([("tools/list", {}), ("tools/call", {"name": "finance_record"}),
                                    ("tools/call", {"name": "memory_save", "arguments": {"layer": "L0"}})]):
            data.write((json.dumps({"token": "local-test", "request": {"id": i, "method": m, "params": p}}) + "\n").encode())
        data.seek(0)
        buf = io.StringIO()
        with mock.patch.object(signal, "alarm", create=True), mock.patch.object(receive_snapshot.http.client, "HTTPConnection") as client, \
                mock.patch.object(hub_config, "ALLOWED_RELAY_TOOLS", ["memory_profile", "memory_save"]), redirect_stdout(buf):
            response = client.return_value.getresponse.return_value
            response.status = 200
            response.read.return_value = json.dumps({"result": {"tools": tools_catalog.TOOLS}}).encode()
            receive_snapshot.relay(data)
        catalog, denied, restricted = [json.loads(s) for s in buf.getvalue().splitlines()]
        self.assertEqual({t["name"] for t in catalog["result"]["tools"]}, {"memory_profile", "memory_save"})
        self.assertIn("error", denied)
        self.assertIn("error", restricted)
        client.return_value.request.assert_called_once()

    def test_missing_today_and_amount_limit(self):
        import datetime
        from memory_hub.managers.hub_finance import _entry
        today = datetime.date.today().isoformat()
        tomorrow = (datetime.date.today() + datetime.timedelta(days=1)).isoformat()
        book = {"accounts": [{"id": "a", "name": "现金", "kind": "cash"}],
                "categories": {"支出": ["餐饮"]}}
        with self.assertRaises(ValueError):
            _entry(book, {"type": "支出", "category": "餐饮", "amount_yuan": 1,
                          "account": "现金", "date": tomorrow})
        with self.assertRaises(ValueError):
            _entry(book, {"type": "支出", "category": "餐饮", "amount_yuan": 10001,
                          "account": "现金", "date": today})

    def test_retries_and_two_purchases(self):
        book = {"today": "2026-01-01", "accounts": [{"id": "a", "name": "现金"}, {"id": "b", "name": "卡"}]}
        p = dict(account="现金", type="支出", category="餐饮", amount_yuan=0.29, date=book["today"])
        def send(**args):
            return fin.record_entry({**p, **args}, require_operation=True)
        with mock.patch.multiple(hub_config, FINANCE_WRITE_ENABLED=True, FINANCE_API_URL="https://example.invalid",
                                 FINANCE_AGENT_TOKEN="fake"), mock.patch.object(fin, "_api_get", return_value=book), \
                mock.patch.object(fin, "_api_post", return_value={"ids": ["e"]}) as post:
            for invalid in ({}, {"requestId": ""}, {"requestId": "中文"}, {"requestId": "x", "type": "退款"},
                            {"requestId": "x", "type": "转账"}, {"requestId": "x", "date": "2025-02-29"},
                            {"requestId": "x", "type": "还款", "toId": "卡", "fee": True},
                            {"requestId": "x", "fee_yuan": 0.1}, {"requestId": "x", "source": "history"}):
                self.assertFalse(send(**invalid)["ok"])
            post.assert_not_called()
            for ident in ("buy.1", "buy.1", "buy.2"):
                self.assertTrue(send(requestId=ident)["ok"])
            self.assertEqual([c.args[2]["requestId"] for c in post.call_args_list], ["buy.1", "buy.1", "buy.2"])
            for kind in ("转账", "借款", "还款"):
                extra = {"fee_yuan": "0.29"} if kind == "还款" else {}
                self.assertTrue(send(requestId="p", type=kind, toId="卡", **extra)["ok"])
                self.assertEqual(post.call_args.args[2]["entry"]["toId"], "b")
            self.assertEqual(post.call_args.args[2]["entry"]["fee"], 29)
            self.assertTrue(send(requestId="r", type="退款", originalId="entry-1")["ok"])
            self.assertEqual(post.call_args.args[2]["entry"]["originalId"], "entry-1")

