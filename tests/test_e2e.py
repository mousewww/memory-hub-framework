"""End-to-end golden scenario: incremental ingest -> grading -> critic -> write-back -> recall."""
import collections
import json
import sqlite3
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE / "src"))

from memory_hub import hub_config  # noqa: E402
from memory_hub.core import hub_core, hub_feedback, hub_ingest  # noqa: E402
from memory_hub.events import event_build  # noqa: E402
from memory_hub.llm import hub_llm  # noqa: E402
from memory_hub.managers import (  # noqa: E402
    hub_critic, hub_growth, hub_obs, hub_profile, hub_review,
)
from memory_hub.server import mcp_server  # noqa: E402


def msg(mid, seq, role, body, ts):
    return (mid, seq, role, ts, body)


class GoldenScenarioTest(unittest.TestCase):
    def test_full_memory_lifecycle(self):
        with tempfile.TemporaryDirectory() as td:
            dbp = Path(td) / "e2e.db"
            with closing(hub_core.open_db(dbp)):
                pass
            with closing(hub_ingest.connect(dbp)) as db:
                hub_review.ensure_schema(db, commit=True)
                hub_critic.ensure_schema(db, commit=True)
                hub_profile.ensure_schema(db, commit=True)
                hub_growth.ensure_schema(db, commit=True)
                hub_obs.ensure_schema(db, commit=True)
                event_build.ensure_event_schema(db)

                # 1. Conversation A receives 100 messages, then B 10, then A +100 more
                t0 = 1700000000.0
                batch1 = [msg(f"m{i}", i, "user" if i % 2 == 0 else "assistant",
                              f"昨天聊到的第{i}句", t0 + i) for i in range(100)]
                s1 = collections.Counter()
                hub_ingest.merge(db, "codex", "A", "A", t0, t0 + 100, batch1, "b1", s1)
                db.commit()
                self.assertEqual(db.execute("select msg_count from conversations where id='codex:A'").fetchone()[0], 100)
                h1 = db.execute("select content_hash from conversations where id='codex:A'").fetchone()[0]

                s2 = collections.Counter()
                hub_ingest.merge(db, "codex", "B", "B", t0 + 200, t0 + 210,
                                 [msg("b0", 0, "user", "今天写了10句", t0 + 200)], "b2", s2)
                db.commit()

                batch3 = batch1 + [msg(f"m{i}", i, "user" if i % 2 == 0 else "assistant",
                                       f"续聊的第{i}句", t0 + 300 + i) for i in range(100, 200)]
                s3 = collections.Counter()
                hub_ingest.merge(db, "codex", "A", "A", t0, t0 + 500, batch3, "b3", s3)
                db.commit()
                row = db.execute("select msg_count, content_hash from conversations where id='codex:A'").fetchone()
                self.assertEqual(row[0], 200)
                self.assertNotEqual(row[1], h1)
                self.assertEqual(s3["new_rows"], 100)
                self.assertEqual(s3["same"], 100)

                # 2. Distill L2 on full text, quote verification keeps verbatim quotes
                llm = hub_llm.pipeline_llm("test-model")
                llm["base"] = "https://offline.test/v1"
                fake = json.dumps({
                    "title": "续聊演示", "summary": "用户昨天聊了100句，今天又续聊100句。",
                    "decisions": "", "entities": [], "tags": [],
                    "quotes": [{"quote": "昨天聊到的第0句", "role": "user"}],
                }, ensure_ascii=False)
                with mock.patch("memory_hub.llm.hub_llm.call_llm", return_value=fake):
                    res = hub_llm.distill_l2(db, limit=1, workers=1, llm=llm, only_cids=["codex:A"])
                self.assertEqual(res["processed"], 1)

                # 3. Impact grading: daily trivia vs core change vs recent interest
                self.assertEqual(hub_profile.classify_event("打车11元，早餐6.5元")["impact"], "trivial")
                self.assertEqual(hub_profile.classify_event("最近在研究投资")["impact"], "recent_focus")
                core = hub_profile.apply_impact(db, "今天正式离职了", "今天正式离职了",
                                                row_id=1, conversation_id="codex:A")
                self.assertTrue(core["queued_for_critic"])
                rid = core["review_id"]

                # 4. Manager C: deterministic unsure -> read-only Agent with valid quote -> writes state
                def agent_fn(system, prompt):
                    return json.dumps({"verdict": "confirm",
                                       "evidence": [{"row_id": 1, "quote": "昨天聊到的第0句"}],
                                       "reason": "confirmed"}, ensure_ascii=False)

                with mock.patch("memory_hub.managers.hub_obs.emit", wraps=hub_obs.emit):
                    verdict = hub_critic.verify_item(db, rid, notify=False, use_agent=True, agent_fn=agent_fn)
                # A verbatim but unrelated quote cannot authorize a profile change.
                self.assertEqual(verdict["verdict"], "unsure")
                self.assertFalse(db.execute("select 1 from memory_states where key='verified_change'").fetchone())
                mid = db.execute(
                    "insert into messages(conversation_id,external_id,seq,role,created_at,body) "
                    "values('codex:A','departure',210,'user',?,'我今天正式离职了')", (t0 + 510,)
                ).lastrowid
                db.commit()

                def supported_agent(system, prompt):
                    return json.dumps({"verdict": "confirm",
                                       "evidence": [{"row_id": mid, "quote": "我今天正式离职了"}]})

                verdict = hub_critic.verify_item(db, rid, notify=False, use_agent=True, agent_fn=supported_agent)
                self.assertEqual(verdict["verdict"], "confirm")
                self.assertEqual(hub_review.pending(db), [])
                st = db.execute("select value,source,quote from memory_states where key='verified_change'").fetchone()
                self.assertEqual(st["value"], "今天正式离职了")
                self.assertEqual(st["source"], "critic_c")

                # 5. Human endorsement ("对啊对啊，就是这样") -> confirm -> labeled answer in recall
                db.execute(
                    "insert into messages(conversation_id,external_id,seq,role,created_at,body) "
                    "values('codex:A','ahyp',299,'assistant',?,'你是不是最近在研究投资？')", (time.time(),)
                )
                uid = db.execute(
                    "insert into messages(conversation_id,external_id,seq,role,created_at,body) "
                    "values('codex:A','uconfirm',300,'user',?,'对啊对啊，就是这样')", (time.time(),)
                ).lastrowid
                end = hub_review.record_endorsement(db, "codex:A", uid, "对啊对啊，就是这样")
                self.assertIsNotNone(end)
                eid = hub_review.pending(db)[0]["id"]
                hub_review.answer(db, eid, "confirm")
                answers = hub_feedback.load_rules(db, "投资")
                self.assertTrue(any("【用户确认过的推断】" in a for a in answers["answers"]))

                # 6. Natural correction -> zero-effort growth signal + observable run_id
                db.execute(
                    "insert into messages(conversation_id,external_id,seq,role,created_at,body) "
                    "values('codex:A','ucorr',301,'user',?,'不对，我其实没有离职')", (time.time(),)
                )
                db.commit()
                gh = hub_growth.harvest_conversations(db)
                self.assertGreaterEqual(gh["emitted"], 1)
                with hub_obs.run_context() as run_id:
                    hub_obs.emit(db, "e2e", "completed", {"messages": 202})
                self.assertEqual(len(hub_obs.recent(db, run_id=run_id)), 1)

                # 7. MCP read path returns 15 core tools and profile block
                tools = [t["name"] for t in mcp_server.TOOLS]
                self.assertEqual(len(tools), 15)
                txt = mcp_server.handle_tool(dbp, "memory_profile", {})["content"][0]["text"]
                self.assertIn("当前状态", txt)


if __name__ == "__main__":
    unittest.main()
