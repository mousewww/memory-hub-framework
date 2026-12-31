"""Regression cases for evidence, review fairness and dated retrieval."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from memory_hub.core import hub_core, hub_recall, hub_read_policy
from memory_hub.managers import hub_review, hub_critic, hub_state_policy, hub_writeback
from memory_hub.pipeline import state_maint, state_rules
from memory_hub.server import mcp_server


class ReviewIntegration(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "example.db"
        self.db = db = hub_core.open_db(self.path)
        self.addCleanup(db.close)
        hub_review.ensure_schema(db)
        state_maint.ensure_ops_schema(db)
        for cid in ("a", "b"):
            db.execute("insert into conversations(id,source,external_id,title,content_hash,updated_at) "
                       "values(?,'codex',?,'示例','h',100)", (cid, cid))
        db.commit()

    def message(self, value, cid="a", noise=0):
        count = self.db.execute("select count(*) from messages").fetchone()[0]
        rid = self.db.execute(
            "insert into messages(conversation_id,external_id,seq,role,body,created_at,is_noise) "
            "values(?,?,?,'user',?,?,?)", (cid, str(count), count, value, 1000 + count, noise)).lastrowid
        self.db.commit()
        return rid

    def call(self, name, **args):
        return mcp_server.handle_tool(self.path, name, args)["content"][0]["text"]

    def test_unseen_first_then_backoff_until_evidence_changes(self):
        ids = [hub_review.enqueue(self.db, "profile_review", f"事项{i}", {"conversation_id": "a"}) for i in range(3)]
        def run():
            return [r["item_id"] for r in hub_critic.review_pending(self.db, limit=1, notify=False, use_agent=False)]
        self.assertEqual([run(), run(), run(), run()], [[ids[0]], [ids[1]], [ids[2]], []])
        self.message("其他会话", "b")
        self.assertEqual(run(), [])
        self.message("原会话新增")
        self.assertEqual(run(), [ids[0]])

    def test_wrong_conversation_or_clipped_negation_does_not_confirm(self):
        quote = "今天正式离职了"
        item = hub_review.enqueue(self.db, "profile_review", quote, {"conversation_id": "a"})
        for cid, body in [("b", quote), ("a", "不是说我今天正式离职了，只是问问？")]:
            rid = self.message(body, cid)
            fn = lambda *args: json.dumps({"verdict": "confirm", "evidence": [{"row_id": rid, "quote": quote}]})
            got = hub_critic.verify_item(self.db, item, notify=False, use_agent=True, agent_fn=fn)
            self.assertNotEqual(got["verdict"], "confirm")
        self.assertFalse(hub_recall.get_states(self.db))
        self.assertIsNone(hub_state_policy.verify_quote(self.db, "a", [rid], quote))
        self.assertIsNone(hub_state_policy.verify_quote(self.db, "b", [self.message("我昨天入职了", "b", 1)], "我昨天入职了"))

    def test_company_must_be_grounded_in_quote(self):
        self.assertEqual(state_rules.find_company("我刚入职示例公司", ["别家科技"]), "示例公司")
        self.assertNotEqual(hub_critic.quote_relation("入职别家科技", "我刚入职示例公司"), "support")

    def test_family_member_events_are_not_user_state(self):
        for text in ("我老公今天离职了", "我妈今天搬进阳光公寓了", "我爸今天入职了示例科技"):
            sem = hub_state_policy.classify_statement(text, text, "fact")
            self.assertEqual(sem["subject"], "other", text)

    def test_entity_grounding_rejects_same_prefix_and_other_city(self):
        self.assertNotEqual(hub_critic.quote_relation("用户已经入职中国科技", "我刚入职中国银行"), "support")
        self.assertNotEqual(hub_critic.quote_relation("用户搬入北京公寓", "我上周搬入上海公寓了"), "support")
        self.assertEqual(hub_critic.quote_relation("用户已经入职中国科技", "我刚入职中国科技"), "support")

    def test_confirm_then_retract_preserves_only_history(self):
        t = {"domain": "career", "key": "company", "value": "示例科技"}
        item = hub_review.enqueue(self.db, "profile_review", "公司更正", {"target": t})
        denied = json.loads(self.call("memory_review", action="confirm", id=item))
        self.assertEqual(denied["error"], "human_confirmation_required")
        for _ in range(2):
            result = hub_review.answer(self.db, item, "confirm")
            self.assertEqual(result["verdict"], "confirm")
        self.assertEqual(len(hub_recall.get_states(self.db)), 2)
        self.assertIn("示例科技", self.call("memory_profile"))
        hub_review.answer(self.db, item, "reject")
        self.assertEqual(json.loads(self.call("memory_state")), [])
        hist = json.loads(self.call("memory_state", include_history=True))
        self.assertEqual([r["status"] for r in hist], ["historical", "historical"])
        self.assertNotIn("示例科技", self.call("memory_profile"))

    def test_nested_transaction_rolls_back_writeback_without_losing_caller_work(self):
        item = hub_review.enqueue(self.db, "profile_review", "待定")
        self.db.execute("update conversations set title='keep' where id='a'")
        with patch.object(hub_writeback, "apply_decision", side_effect=RuntimeError("fail")):
            with self.assertRaises(RuntimeError):
                hub_review.answer(self.db, item, "confirm")
        self.assertTrue(self.db.in_transaction)
        self.assertEqual(self.db.execute("select title from conversations where id='a'").fetchone()[0], "keep")
        self.assertEqual(len(hub_review.pending(self.db)), 1)

    def test_same_hash_stale_and_pending_are_visible(self):
        self.db.execute("insert into l2_digests(conversation_id,source,title,summary,updated_at,source_hash,distill_mode) "
                        "values('a','codex','示例公司','示例公司旧资料',100,'h','stale')")
        self.db.commit()
        hub_review.enqueue(self.db, "state_review", "示例公司离职待确认")
        self.assertIn("待核实", self.call("memory_profile"))
        self.assertIn("摘要落后", self.call("memory_profile"))
        self.assertIn("待核实", self.call("memory_recall", query="目前公司"))
        self.assertIn("待重新提炼", self.call("memory_recall", query="示例公司", layers="L2"))
        self.assertIn("过期摘要", self.call("memory_timeline"))

    def test_contradictions_are_not_current(self):
        for key, value in (("company", "示例公司"), ("role", "已离职")):
            state_rules.apply_state(self.db, "career", key, value, effective_from=100, source="critic_c",
                                    source_conv_id="a", source_row_id=None, quote="", note="", confidence="high",
                                    stability="evolving", change_type="confirmed", reason="test")
        self.db.commit()
        self.assertEqual(len(hub_read_policy.questionable_current_rows(self.db)), 2)
        self.assertFalse(hub_recall.get_states(self.db))
        self.assertIn("待核实", self.call("memory_profile"))
        self.assertNotIn("示例公司", state_maint.sync_current_status_l0(self.db).get("content", ""))

