"""Tests for impact grading, two-layer profile and manager C re-verification."""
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
from memory_hub.managers import hub_profile  # noqa: E402
from memory_hub.managers import hub_review  # noqa: E402
from memory_hub.server import mcp_server  # noqa: E402


def make_db(td):
    db = hub_core.open_db(Path(td) / "p.db")
    hub_review.ensure_schema(db, commit=True)
    hub_profile.ensure_schema(db, commit=True)
    hub_critic.ensure_schema(db, commit=True)
    hub_core.save_l0_profile(db, "core_profile", "长期画像样例内容", category="profile",
                             source="test", change_reason="initial")
    db.execute(
        "insert into conversations(id,source,external_id,title,created_at,updated_at,msg_count,char_count,content_hash) "
        "values('c1','manual','c1','t',?,?,0,0,'')", (time.time(), time.time())
    )
    return db


def add_msg(db, role, body, cid="c1"):
    cur = db.execute(
        "insert into messages(conversation_id,external_id,seq,role,created_at,body) values(?,?,?,?,?,?)",
        (cid, f"e{db.execute('select count(*) from messages').fetchone()[0]+1}",
         db.execute("select count(*) from messages where conversation_id=?", (cid,)).fetchone()[0],
         role, time.time(), body),
    )
    db.commit()
    return cur.lastrowid


class ImpactTest(unittest.TestCase):
    def test_classify_event(self):
        self.assertEqual(hub_profile.classify_event("今天打车去上班，早上吃了早餐")["impact"], "trivial")
        self.assertEqual(hub_profile.classify_event("最近在研究投资，开始关注游戏领域")["impact"], "recent_focus")
        self.assertEqual(hub_profile.classify_event("想离职，在考虑换工作")["impact"], "recent_focus")
        self.assertEqual(hub_profile.classify_event("今天正式离职了")["impact"], "core_profile")
        self.assertEqual(hub_profile.classify_event("昨天搬到了新住处")["impact"], "core_profile")

    def test_apply_impact_routes_correctly(self):
        with tempfile.TemporaryDirectory() as td, closing(make_db(td)) as db:
            rid = add_msg(db, "user", "今天早上吃了早餐，然后打车")
            r1 = hub_profile.apply_impact(db, "今天早上吃了早餐", "今天早上吃了早餐", rid, "c1")
            self.assertFalse(r1["changed"])
            self.assertEqual(db.execute("select count(*) from recent_focus").fetchone()[0], 0)
            rid2 = add_msg(db, "user", "最近在研究投资")
            r2 = hub_profile.apply_impact(db, "最近在研究投资", "最近在研究投资", rid2, "c1")
            self.assertTrue(r2["changed"])
            self.assertEqual(db.execute("select count(*) from recent_focus").fetchone()[0], 1)
            rid3 = add_msg(db, "user", "今天正式离职了")
            r3 = hub_profile.apply_impact(db, "今天正式离职了", "今天正式离职了", rid3, "c1")
            self.assertTrue(r3["queued_for_critic"])
            self.assertEqual(hub_review.pending(db)[0]["kind"], "profile_review")

    def test_two_layer_context_and_expiry(self):
        with tempfile.TemporaryDirectory() as td, closing(make_db(td)) as db:
            hub_profile.upsert_focus(db, "研究投资", "interest",
                                     evidence={"quote": "最近在研究投资", "row_id": 1},
                                     stated_at=time.time())
            ctx = hub_profile.default_context(db)
            self.assertEqual(ctx["core_profile"], "长期画像样例内容")
            self.assertEqual(len(ctx["recent_focus"]), 1)
            self.assertIn("[近期关注", hub_profile.render_focus_block(ctx["recent_focus"]))
            db.execute("update recent_focus set stated_at=?", (time.time() - 200 * 86400,))
            db.commit()
            self.assertEqual(hub_profile.expire_stale(db, days=90), 1)
            self.assertEqual(hub_profile.active_focus(db), [])

    def test_mcp_profile_includes_recent_focus(self):
        with tempfile.TemporaryDirectory() as td, closing(make_db(td)) as db:
            hub_profile.upsert_focus(db, "关注游戏领域", "interest",
                                     evidence={"quote": "最近在关注游戏领域"})
            path = Path(td) / "p.db"
            res = mcp_server.handle_tool(path, "memory_profile", {})
            text = res["content"][0]["text"]
            self.assertIn("长期画像样例内容", text)
            self.assertIn("[近期关注", text)
            self.assertIn("关注游戏领域", text)


class CriticTest(unittest.TestCase):
    def test_high_confidence_auto_approves_and_records_state(self):
        with tempfile.TemporaryDirectory() as td, closing(make_db(td)) as db:
            add_msg(db, "user", "今天正式离职了，已经办完手续")
            add_msg(db, "user", "确认一下，我昨天已经从原公司离职")
            rid = add_msg(db, "user", "今天正式离职了")
            item = hub_review.enqueue(db, "profile_review", "今天正式离职了",
                                      evidence={"row_id": rid, "quote": "今天正式离职了"})
            with mock.patch("memory_hub.pipeline.health_check.notify") as notify:
                res = hub_critic.verify_item(db, item, notify=True)
            self.assertEqual(res["verdict"], "confirm")
            self.assertGreaterEqual(res["support"], 2)
            self.assertFalse(res["notified_user"])
            notify.assert_not_called()
            self.assertEqual(hub_review.pending(db), [])
            st = db.execute("select value,source from memory_states where key='verified_change'").fetchone()
            self.assertEqual(st["source"], "critic_c")
            self.assertIn("离职", st["value"])

    def test_contradiction_auto_rejects(self):
        with tempfile.TemporaryDirectory() as td, closing(make_db(td)) as db:
            add_msg(db, "user", "并没有离职，我只是想换工作")
            add_msg(db, "user", "没有离职，还在原公司")
            item = hub_review.enqueue(db, "profile_review", "今天正式离职了")
            res = hub_critic.verify_item(db, item, notify=False)
            self.assertEqual(res["verdict"], "reject")
            self.assertEqual(hub_review.pending(db), [])

    def test_unsure_escalates_to_user(self):
        with tempfile.TemporaryDirectory() as td, closing(make_db(td)) as db:
            add_msg(db, "user", "最近在考虑职业方向")
            item = hub_review.enqueue(db, "profile_review", "今天正式离职了")
            with mock.patch("memory_hub.pipeline.health_check.notify", return_value="ok") as notify:
                res = hub_critic.verify_item(db, item, notify=True)
            self.assertEqual(res["verdict"], "unsure")
            self.assertTrue(res["notified_user"])
            notify.assert_called_once()
            self.assertEqual(len(hub_review.pending(db)), 1)
            # Human can still resolve it later
            hub_review.answer(db, item, "reject", note="其实没有离职")
            self.assertEqual(hub_review.pending(db), [])


if __name__ == "__main__":
    unittest.main()
