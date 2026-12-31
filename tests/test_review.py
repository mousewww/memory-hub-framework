"""Tests for endorsement capture, human confirmation queue, and MCP review tool."""
import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from memory_hub import hub_config  # noqa: E402

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE / "src"))

from memory_hub.core import hub_core  # noqa: E402
from memory_hub.core import hub_feedback  # noqa: E402
from memory_hub.core import hub_ingest  # noqa: E402
from memory_hub.managers import hub_review  # noqa: E402
from memory_hub.server import mcp_server  # noqa: E402


def make_db(td):
    path = Path(td) / "r.db"
    with closing(hub_core.open_db(path)) as init:
        init.commit()
    db = hub_ingest.connect(path)
    hub_review.ensure_schema(db, commit=True)
    hub_feedback.ensure_schema(db, commit=True)
    db.execute(
        "insert or ignore into conversations(id,source,external_id,title,created_at,updated_at,msg_count,char_count,content_hash) "
        "values('c1','manual','c1','t',1700000000,1700000100,0,0,'')"
    )
    db.executemany(
        "insert into messages(conversation_id,external_id,seq,role,created_at,body) values(?,?,?,?,?,?)",
        [
            ("c1", "m1", 0, "user", 1700000000.0, "我今天不太开心"),
            ("c1", "m2", 1, "assistant", 1700000010.0, "你是不是因为最近工作上的事不开心？"),
            ("c1", "m3", 2, "user", 1700000020.0, "对啊对啊，就是这样"),
        ],
    )
    db.commit()
    return db


class ConfirmationTest(unittest.TestCase):
    def test_classify_confirmation(self):
        self.assertEqual(hub_review.classify_confirmation("对啊对啊，就是这样"), "explicit")
        self.assertEqual(hub_review.classify_confirmation("没错"), "explicit")
        self.assertEqual(hub_review.classify_confirmation("嗯"), "soft")
        self.assertIsNone(hub_review.classify_confirmation("对啊，其实我还换了城市"))
        self.assertIsNone(hub_review.classify_confirmation("今天去超市买了东西"))

    def test_endorsement_keeps_both_quotes_and_never_writes_fact(self):
        with tempfile.TemporaryDirectory() as td, closing(make_db(td)) as db:
            found = hub_review.scan_conversation(db, "c1")
            self.assertEqual(len(found), 1)
            self.assertEqual(found[0]["strength"], "explicit")
            rows = db.execute("select * from user_endorsements").fetchall()
            self.assertEqual(len(rows), 1)
            self.assertIn("工作", rows[0]["proposition"])
            self.assertIn("不开心", rows[0]["assistant_quote"])
            self.assertEqual(rows[0]["user_quote"], "对啊对啊，就是这样")
            # No fabricated fact in event_index
            self.assertEqual(db.execute("select count(*) from event_index").fetchone()[0], 0)
            items = hub_review.pending(db)
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["kind"], "endorsement")
            self.assertIn("【用户确认过】", hub_review.digest(db))
            self.assertIn("非你直接陈述", hub_review.digest(db))

    def test_confirm_promotes_and_feedback_surfaces_labeled_answer(self):
        with tempfile.TemporaryDirectory() as td, closing(make_db(td)) as db:
            hub_review.scan_conversation(db, "c1")
            item = hub_review.pending(db)[0]
            res = hub_review.answer(db, item["id"], "confirm")
            self.assertEqual(res["verdict"], "confirm")
            self.assertEqual(
                db.execute("select status from user_endorsements where id=?", (item["ref_id"],)).fetchone()[0],
                "promoted",
            )
            ans = hub_review.confirmed_answers(db, {"工作", "不开心"})
            self.assertEqual(len(ans), 1)
            self.assertIn("【用户确认过的推断】", ans[0])
            self.assertIn("对啊对啊，就是这样", ans[0])
            rules = hub_feedback.load_rules(db, "工作 不开心")
            self.assertTrue(any("【用户确认过的推断】" in a for a in rules["answers"]))

    def test_reject_retracts_and_does_not_requeue(self):
        with tempfile.TemporaryDirectory() as td, closing(make_db(td)) as db:
            hub_review.scan_conversation(db, "c1")
            item = hub_review.pending(db)[0]
            hub_review.answer(db, item["id"], "reject", note="其实是别的原因")
            self.assertEqual(
                db.execute("select status from user_endorsements where id=?", (item["ref_id"],)).fetchone()[0],
                "retracted",
            )
            self.assertEqual(hub_review.pending(db), [])
            self.assertEqual(hub_review.confirmed_answers(db, {"工作"}), [])
            # Re-scanning the same messages does not create a second endorsement
            hub_review.scan_conversation(db, "c1")
            self.assertEqual(db.execute("select count(*) from user_endorsements").fetchone()[0], 1)

    def test_collect_signals_is_idempotent(self):
        with tempfile.TemporaryDirectory() as td, closing(make_db(td)) as db:
            db.execute("insert into event_index(id,conversation_id,event,quote,confidence,stated_at) "
                       "values(1,'c1','可能换城市','大概想换个地方','low',null)")
            db.commit()
            self.assertEqual(hub_review.collect_signals(db)["enqueued"], 1)
            self.assertEqual(hub_review.collect_signals(db)["enqueued"], 0)
            self.assertIn("【低置信事件】", hub_review.digest(db))

    def test_mcp_review_tool(self):
        with tempfile.TemporaryDirectory() as td, closing(make_db(td)) as db:
            hub_review.scan_conversation(db, "c1")
            res = mcp_server.handle_tool(Path(td) / "r.db", "memory_review", {"action": "list"})
            payload = json.loads(res["content"][0]["text"])
            self.assertEqual(len(payload["items"]), 1)
            item_id = payload["items"][0]["id"]
            res2 = mcp_server.handle_tool(Path(td) / "r.db", "memory_review",
                                          {"action": "confirm", "id": item_id})
            self.assertEqual(json.loads(res2["content"][0]["text"])["error"], "human_confirmation_required")
            self.assertEqual(len(hub_review.pending(db)), 1)
            with mock.patch.object(hub_config, "MCP_REVIEW_DECISIONS", True):
                res3 = mcp_server.handle_tool(Path(td) / "r.db", "memory_review",
                                              {"action": "confirm", "id": item_id})
                self.assertEqual(json.loads(res3["content"][0]["text"])["verdict"], "confirm")
            self.assertEqual(hub_review.pending(db), [])


if __name__ == "__main__":
    unittest.main()
