"""Tests for Manager C's read-only Agent escalation and quote hard gate."""
import json
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE / "src"))

from memory_hub.core import hub_core  # noqa: E402
from memory_hub.managers import hub_critic  # noqa: E402
from memory_hub.managers import hub_review  # noqa: E402
from memory_hub.llm import roles  # noqa: E402


def make_db(td):
    db = hub_core.open_db(Path(td) / "ca.db")
    db.execute(
        "insert into conversations(id,source,external_id,title,created_at,updated_at,msg_count,char_count,content_hash) "
        "values('c1','codex','e1','t',?,?,0,0,'')", (time.time(), time.time())
    )
    db.commit()
    hub_review.ensure_schema(db, commit=True)
    hub_critic.ensure_schema(db, commit=True)
    return db


def add_user_msg(db, body):
    cur = db.execute(
        "insert into messages(conversation_id,external_id,seq,role,created_at,body) values(?,?,?,?,?,?)",
        ("c1", f"e{db.execute('select count(*) from messages').fetchone()[0]+1}",
         db.execute("select count(*) from messages").fetchone()[0],
         "user", time.time(), body),
    )
    db.commit()
    return cur.lastrowid


class CriticAgentTest(unittest.TestCase):
    def test_deterministic_confidence_skips_agent(self):
        with tempfile.TemporaryDirectory() as td, closing(make_db(td)) as db:
            add_user_msg(db, "今天正式离职了，已经办完手续")
            add_user_msg(db, "确认一下，今天正式离职了，手续昨天已办完")
            item = hub_review.enqueue(db, "profile_review", "今天正式离职了")
            fn = mock.Mock(return_value='{"verdict":"confirm"}')
            with mock.patch("memory_hub.pipeline.health_check.notify") as notify:
                res = hub_critic.verify_item(db, item, use_agent=True, agent_fn=fn)
            self.assertEqual(res["verdict"], "confirm")
            fn.assert_not_called()
            notify.assert_not_called()

    def test_agent_resolves_when_deterministic_unsure(self):
        with tempfile.TemporaryDirectory() as td, closing(make_db(td)) as db:
            rid = add_user_msg(db, "我上个月已经从原公司正式离职，现在在家休息")
            item = hub_review.enqueue(db, "profile_review", "今天正式离职了")
            payload = json.dumps({"verdict": "confirm",
                                  "evidence": [{"row_id": rid, "quote": "已经从原公司正式离职"}],
                                  "reason": "明确既成事实"})
            fn = mock.Mock(return_value=payload)
            with mock.patch("memory_hub.pipeline.health_check.notify") as notify:
                res = hub_critic.verify_item(db, item, use_agent=True, agent_fn=fn)
            self.assertEqual(res["verdict"], "confirm")
            self.assertEqual(res["agent"]["verdict"], "confirm")
            self.assertEqual(len(res["agent"]["valid_evidence"]), 1)
            fn.assert_called_once()
            notify.assert_not_called()
            self.assertEqual(hub_review.pending(db), [])
            st = db.execute("select quote,source_row_id from memory_states where key='verified_change'").fetchone()
            self.assertEqual(st["source_row_id"], rid)
            self.assertEqual(st["quote"], "已经从原公司正式离职")
            run = db.execute("select agent_verdict from critic_runs order by id desc limit 1").fetchone()
            self.assertEqual(run["agent_verdict"], "confirm")

    def test_agent_bad_quote_is_rejected_and_escalates_to_user(self):
        with tempfile.TemporaryDirectory() as td, closing(make_db(td)) as db:
            rid = add_user_msg(db, "最近在考虑职业方向")
            item = hub_review.enqueue(db, "profile_review", "今天正式离职了")
            payload = json.dumps({"verdict": "confirm",
                                  "evidence": [{"row_id": rid, "quote": "我已经离职了"}],
                                  "reason": "推测"})
            fn = mock.Mock(return_value=payload)
            with mock.patch("memory_hub.pipeline.health_check.notify", return_value="ok") as notify:
                res = hub_critic.verify_item(db, item, use_agent=True, agent_fn=fn)
            self.assertEqual(res["verdict"], "unsure")
            self.assertEqual(res["agent"]["valid_evidence"], [])
            self.assertTrue(res["notified_user"])
            notify.assert_called_once()
            self.assertEqual(len(hub_review.pending(db)), 1)

    def test_agent_unsure_escalates_to_user(self):
        with tempfile.TemporaryDirectory() as td, closing(make_db(td)) as db:
            add_user_msg(db, "最近在考虑职业方向")
            item = hub_review.enqueue(db, "profile_review", "今天正式离职了")
            fn = mock.Mock(return_value='{"verdict":"unsure","evidence":[],"reason":"只是考虑"}')
            with mock.patch("memory_hub.pipeline.health_check.notify", return_value="ok") as notify:
                res = hub_critic.verify_item(db, item, use_agent=True, agent_fn=fn)
            self.assertEqual(res["verdict"], "unsure")
            self.assertTrue(res["notified_user"])
            notify.assert_called_once()
            self.assertEqual(len(hub_review.pending(db)), 1)

    def test_agent_disabled_by_default(self):
        with tempfile.TemporaryDirectory() as td, closing(make_db(td)) as db:
            add_user_msg(db, "最近在考虑职业方向")
            item = hub_review.enqueue(db, "profile_review", "今天正式离职了")
            fn = mock.Mock()
            with mock.patch("memory_hub.pipeline.health_check.notify", return_value="ok"):
                res = hub_critic.verify_item(db, item, agent_fn=fn)
            self.assertEqual(res["verdict"], "unsure")
            fn.assert_not_called()

    def test_role_registry_and_readonly_agent_file(self):
        sys_text = roles.system_prompt("critic")
        self.assertIn("逐字", sys_text)
        md = roles.agent_markdown("critic")
        self.assertIn('action: "memory_search_exact"', md)
        self.assertIn('effect: deny', md)
        with tempfile.TemporaryDirectory() as td:
            out = roles.install_agents(Path(td))
            self.assertTrue(any(p.name == "critic.md" for p in out))
            self.assertIn("memory_events", (Path(td) / "critic.md").read_text("utf-8"))


if __name__ == "__main__":
    unittest.main()
