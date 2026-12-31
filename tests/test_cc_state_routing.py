"""Offline regression tests for semantic state routing through automatic maintenance."""
import datetime as _dt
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

from memory_hub import hub_schema  # noqa: E402
from memory_hub.core.hub_core import LOCAL_TZ  # noqa: E402
from memory_hub.core.hub_ingest import connect  # noqa: E402
from memory_hub.events import event_build, event_store  # noqa: E402
from memory_hub.managers import hub_critic, hub_profile, hub_review  # noqa: E402
from memory_hub.pipeline import state_maint  # noqa: E402


def _ts(year: int, month: int, day: int) -> float:
    return _dt.datetime(year, month, day, 12, 0, tzinfo=LOCAL_TZ).timestamp()


def _ev(event: str, quote: str, entities: list[str], kind: str = "fact",
        confidence: str = "high") -> dict:
    return {"event": event, "entities": entities, "kind": kind, "time": "", "status": "",
            "quote": quote, "seq_range": [0, 0], "confidence": confidence}


class StateRoutingTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.db_path = Path(self.td.name) / "routing.db"
        raw = sqlite3.connect(self.db_path)
        raw.execute("pragma journal_mode=WAL")
        hub_schema.ensure_schema(raw)
        raw.close()
        self.db = connect(self.db_path)

    def tearDown(self):
        self.db.close()
        self.td.cleanup()

    def _add_conv(self, cid: str, body: str, ts: float) -> int:
        self.db.execute(
            "insert into conversations(id,source,external_id,title,created_at,updated_at,msg_count,"
            "char_count,content_hash) values(?,?,?,?,?,?,?,?,?)",
            (cid, cid.split(":")[0], cid.split(":")[-1], "synthetic", ts, ts, 1, len(body), "h1"),
        )
        cur = self.db.execute(
            "insert into messages(conversation_id,external_id,seq,role,created_at,body) values(?,?,?,?,?,?)",
            (cid, "m0", 0, "user", ts, body),
        )
        self.db.commit()
        return cur.lastrowid

    def _build(self, cid: str, events: list[dict]) -> dict:
        with mock.patch.object(event_store, "extract", return_value=(events, 0, [])):
            return event_store.build(self.db, [(cid, "synthetic")], {"model": "test-model"}, force=True)

    def _active(self, domain: str, key: str):
        return self.db.execute(
            "select value, effective_from, source, quote, source_event_uid from memory_states "
            "where domain=? and key=? and valid_to is null order by effective_from desc limit 1",
            (domain, key),
        ).fetchone()

    def _routing(self, quote: str):
        return self.db.execute(
            "select * from state_routing_log where quote like ? order by id desc limit 1",
            (f"%{quote[:20]}%",),
        ).fetchone()

    def test_concern_about_resigning_is_not_an_occurred_resignation(self):
        quote = "年底离职了也不好找新工作"
        cid = "cc:concern"
        self._add_conv(cid, quote, _ts(2026, 1, 10))
        self._build(cid, [_ev("用户担心年底离职难找工作", quote, [], confidence="high")])
        res = state_maint.maintain(self.db)
        types = [c["type"] for c in res["state_changes"]]
        self.assertIn("focus", types)
        self.assertNotIn("resignation", types)
        self.assertIsNone(self._active("career", "company"))
        self.assertIsNone(self._active("career", "role"))
        self.assertEqual(self.db.execute(
            "select count(*) from state_change_log where change_type in ('onboarding','resignation','move')"
        ).fetchone()[0], 0)
        focus = self.db.execute(
            "select topic, category, evidence, status from recent_focus order by id desc limit 1"
        ).fetchone()
        self.assertEqual(focus["category"], "concern")
        self.assertEqual(focus["status"], "active")
        self.assertIn(quote, json.loads(focus["evidence"])[0]["quote"])
        route = self._routing(quote)
        self.assertEqual(route["statement_type"], "hypothetical")
        self.assertEqual(route["subject"], "self")
        self.assertEqual(route["action"], "focus")
        self.assertEqual(route["impact"], "recent_focus")
        self.assertEqual(self.db.execute("select count(*) from pending_confirmations").fetchone()[0], 0)

    def test_negation_never_changes_state_or_becomes_intent(self):
        join = "我2026年3月刚入职示例科技，做软件销售"
        self._add_conv("cc:join", join, _ts(2026, 3, 2))
        self._build("cc:join", [_ev("用户入职示例科技做软件销售", join, ["示例科技"])])
        self.assertIn("onboarding", [c["type"] for c in state_maint.maintain(self.db)["state_changes"]])
        self.assertEqual(self._active("career", "company")["value"].split("（")[0], "示例科技")

        quote = "我没离职"
        self._add_conv("cc:neg", quote, _ts(2026, 3, 20))
        self._build("cc:neg", [_ev("用户从示例科技离职了", quote, ["示例科技"])])
        res = state_maint.maintain(self.db)
        self.assertEqual([c["type"] for c in res["state_changes"]], [])
        comp = self._active("career", "company")
        self.assertIsNotNone(comp)
        self.assertIn("示例科技", comp["value"])
        role = self._active("career", "role")
        self.assertIn("已入职示例科技", role["value"])
        self.assertNotIn("已离职", role["value"])
        self.assertEqual(self.db.execute("select count(*) from recent_focus").fetchone()[0], 0)
        route = self._routing(quote)
        self.assertEqual(route["statement_type"], "negated")
        self.assertEqual(route["action"], "ignore")

    def test_other_person_and_non_user_source_do_not_update_state(self):
        quote = "我同事昨天离职了，办完手续了"
        cid = "cc:other"
        self._add_conv(cid, quote, _ts(2026, 2, 1))
        self._build(cid, [_ev("用户离职了", quote, ["示例科技"])])
        res = state_maint.maintain(self.db)
        self.assertEqual(res["state_changes"], [])
        self.assertEqual(self.db.execute("select count(*) from memory_states").fetchone()[0], 0)
        route = self._routing(quote)
        self.assertEqual(route["subject"], "other")
        self.assertEqual(route["action"], "ignore")

        host_quote = "我2026年3月刚入职示例科技，做软件销售"
        mid = self._add_conv("cc:ai", host_quote, _ts(2026, 3, 2))
        self.db.execute(
            "insert into event_index(conversation_id,event_time,event,entities,status,source,quote,"
            "row_ids,confidence,model,created_at,kind,stated_at,event_ts) values(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("cc:ai", "", "用户入职示例科技", "[\"示例科技\"]", "", "ai", host_quote,
             json.dumps([mid]), "high", "test", _ts(2026, 3, 2), "fact", _ts(2026, 3, 2), None),
        )
        self.db.commit()
        res2 = state_maint.maintain(self.db)
        self.assertEqual(res2["state_changes"], [])
        self.assertEqual(self.db.execute("select count(*) from memory_states").fetchone()[0], 0)
        self.assertEqual(self.db.execute(
            "select count(*) from state_routing_log where conversation_id='cc:ai'"
        ).fetchone()[0], 0)

    def test_plan_and_concern_focus_is_time_windowed(self):
        old = time.time() - 200 * 86400
        quote = "我打算下个月从示例科技离职"
        self._add_conv("cc:plan", quote, old)
        self._build("cc:plan", [_ev("用户计划离职", quote, ["示例科技"], kind="plan")])
        res = state_maint.maintain(self.db)
        self.assertEqual([c["type"] for c in res["state_changes"]], ["focus"])
        self.assertIsNone(self._active("career", "company"))
        focus = self.db.execute("select category, stated_at from recent_focus").fetchone()
        self.assertEqual(focus["category"], "intent")
        self.assertAlmostEqual(focus["stated_at"], old, delta=1)
        self.assertEqual(hub_profile.expire_stale(self.db, days=90), 1)
        self.assertEqual(hub_profile.active_focus(self.db), [])

    def test_explicit_onboarding_resignation_and_move_contract(self):
        join = "我2026年3月刚入职示例科技，做软件销售"
        self._add_conv("cc:join", join, _ts(2026, 3, 2))
        self._build("cc:join", [_ev("用户入职示例科技做软件销售", join, ["示例科技"])])
        r1 = state_maint.maintain(self.db)
        self.assertEqual([c["type"] for c in r1["state_changes"]], ["onboarding"])
        comp = self._active("career", "company")
        role = self._active("career", "role")
        self.assertEqual(comp["value"].split("（")[0], "示例科技")
        self.assertIn("已入职示例科技", role["value"])
        self.assertEqual(comp["source_event_uid"], role["source_event_uid"])
        log = self.db.execute(
            "select evidence_event_id, evidence_event_uid, quote from state_change_log "
            "where change_type='onboarding' order by id limit 1"
        ).fetchone()
        self.assertTrue(log["evidence_event_uid"])
        self.assertEqual(log["quote"], join)

        leave = "我今天从示例科技正式离职了，办完手续"
        self._add_conv("cc:leave", leave, _ts(2026, 4, 2))
        self._build("cc:leave", [_ev("用户从示例科技离职", leave, ["示例科技"])])
        r2 = state_maint.maintain(self.db)
        self.assertEqual([c["type"] for c in r2["state_changes"]], ["resignation"])
        self.assertIsNone(self._active("career", "company"))
        role2 = self._active("career", "role")
        self.assertIn("已离职", role2["value"])
        self.assertIn("示例科技", role2["value"])
        self.assertEqual(role2["quote"], leave)

        move = "今天搬入示例公寓"
        self._add_conv("cc:move", move, _ts(2026, 4, 3))
        self._build("cc:move", [_ev("用户搬入示例公寓", move, ["示例公寓"])])
        r3 = state_maint.maintain(self.db)
        self.assertEqual([c["type"] for c in r3["state_changes"]], ["move"])
        self.assertIn("示例公寓", self._active("life", "residence")["value"])
        self.assertGreaterEqual(self.db.execute("select count(*) from l0_profile_history").fetchone()[0], 3)

    def test_company_mismatch_on_resignation_keeps_state_and_marks_pending(self):
        join = "我2026年3月刚入职示例科技，做软件销售"
        self._add_conv("cc:join", join, _ts(2026, 3, 2))
        self._build("cc:join", [_ev("用户入职示例科技做软件销售", join, ["示例科技"])])
        state_maint.maintain(self.db)
        leave = "我从另一科技离职了"
        self._add_conv("cc:badleave", leave, _ts(2026, 4, 2))
        self._build("cc:badleave", [_ev("用户从另一科技离职", leave, ["另一科技"])])
        res = state_maint.maintain(self.db)
        self.assertEqual([c["type"] for c in res["state_changes"]], ["review"])
        self.assertIn("示例科技", self._active("career", "company")["value"])
        self.assertNotIn("已离职", self._active("career", "role")["value"])
        pending = self.db.execute(
            "select kind, evidence from pending_confirmations where kind='state_review'"
        ).fetchone()
        self.assertIsNotNone(pending)
        evidence = json.loads(pending["evidence"])
        self.assertTrue(evidence["待核"])
        self.assertEqual(evidence["quote"], leave)
        digest = hub_review.digest(self.db)
        self.assertIn("状态待核", digest)
        self.assertIn("待核", digest)

    def test_late_old_onboarding_cannot_override_newer_fact(self):
        new_quote = "我2025年6月刚入职新程科技，做销售"
        self._add_conv("cc:new", new_quote, _ts(2025, 6, 15))
        self._build("cc:new", [_ev("用户入职新程科技", new_quote, ["新程科技"])])
        state_maint.maintain(self.db)
        old_quote = "我2024年1月刚入职旧程科技，做销售"
        self._add_conv("cc:old", old_quote, _ts(2024, 1, 15))
        self._build("cc:old", [_ev("用户入职旧程科技", old_quote, ["旧程科技"])])
        res = state_maint.maintain(self.db)
        self.assertEqual(res["state_changes"], [])
        comp = self._active("career", "company")
        self.assertIn("新程科技", comp["value"])
        self.assertNotIn("旧程科技", comp["value"])
        # One applied onboarding event (company + role rows share one event uid);
        # the late older event must not add any state log entry.
        self.assertEqual(self.db.execute(
            "select count(distinct evidence_event_uid) from state_change_log "
            "where change_type in ('onboarding','resignation','move')"
        ).fetchone()[0], 1)
        self.assertEqual(self.db.execute(
            "select count(*) from state_change_log where quote like '%旧程科技%'"
        ).fetchone()[0], 0)
        self.assertEqual(self.db.execute("select count(*) from pending_confirmations").fetchone()[0], 0)

    def test_breakfast_is_trivial_and_never_touches_profile(self):
        quote = "今天早餐吃了包子"
        self._add_conv("cc:breakfast", quote, _ts(2026, 3, 2))
        self._build("cc:breakfast", [_ev("用户早餐吃包子", quote, [])])
        res = state_maint.maintain(self.db)
        self.assertEqual(res["state_changes"], [])
        self.assertEqual(self.db.execute("select count(*) from memory_states").fetchone()[0], 0)
        self.assertEqual(self.db.execute("select count(*) from recent_focus").fetchone()[0], 0)
        self.assertEqual(self.db.execute("select count(*) from pending_confirmations").fetchone()[0], 0)
        route = self._routing(quote)
        self.assertEqual(route["impact"], "trivial")
        self.assertEqual(route["action"], "ignore")
        self.assertEqual(self.db.execute(
            "select impact from profile_impacts where conversation_id='cc:breakfast' order by id desc limit 1"
        ).fetchone()[0], "trivial")
        again = self._build("cc:breakfast", [_ev("用户早餐吃包子", quote, [])])
        self.assertEqual(again["versions"], 0)
        r2 = state_maint.maintain(self.db)
        self.assertEqual(r2["state_changes"], [])
        self.assertEqual(self.db.execute("select count(*) from state_routing_log").fetchone()[0], 1)

    def test_ambiguous_or_weak_candidate_only_queues_and_repeats_idempotently(self):
        quote = "最近工作可能有变动"
        self._add_conv("cc:weak", quote, _ts(2026, 3, 2))
        self._build("cc:weak", [_ev("用户可能离职", quote, [], confidence="low")])
        r1 = state_maint.maintain(self.db)
        self.assertIn("review", [c["type"] for c in r1["state_changes"]])
        self.assertEqual(self.db.execute("select count(*) from memory_states").fetchone()[0], 0)
        self.assertEqual(self.db.execute("select count(*) from recent_focus").fetchone()[0], 0)
        pending = self.db.execute("select kind, evidence from pending_confirmations").fetchone()
        self.assertEqual(pending["kind"], "state_review")
        self.assertTrue(json.loads(pending["evidence"])["待核"])

        r2 = state_maint.maintain(self.db)
        self.assertEqual(r2["state_changes"], [])
        self.assertEqual(self.db.execute("select count(*) from pending_confirmations").fetchone()[0], 1)
        self.assertEqual(self.db.execute("select count(*) from state_routing_log").fetchone()[0], 1)
        with mock.patch("memory_hub.pipeline.health_check.notify", return_value="ok") as notify:
            critic_res = hub_critic.review_pending(self.db, notify=True)
        self.assertEqual(critic_res[0]["verdict"], "unsure")
        self.assertTrue(critic_res[0]["notified_user"])
        notify.assert_called_once()
        self.assertEqual(len(hub_review.pending(self.db)), 1)

    def test_critic_confirms_weak_state_candidate_from_explicit_user_quote(self):
        join = "我2026年3月刚入职示例科技，做软件销售"
        self._add_conv("cc:join", join, _ts(2026, 3, 2))
        self._build("cc:join", [_ev("用户入职示例科技做软件销售", join, ["示例科技"])])
        state_maint.maintain(self.db)
        leave = "我今天从示例科技正式离职了，办完手续"
        self._add_conv("cc:weakleave", leave, _ts(2026, 4, 2))
        self._build("cc:weakleave", [_ev("用户从示例科技离职", leave, ["示例科技"], confidence="low")])
        r1 = state_maint.maintain(self.db)
        self.assertIn("review", [c["type"] for c in r1["state_changes"]])
        self.assertIn("示例科技", self._active("career", "company")["value"])
        res = hub_critic.review_pending(self.db, notify=False)
        self.assertEqual(res[0]["verdict"], "confirm")
        self.assertIsNone(self._active("career", "company"))
        role = self._active("career", "role")
        self.assertIn("已离职", role["value"])
        self.assertEqual(hub_review.pending(self.db), [])
        self.assertEqual(role["source"], "critic_c")


if __name__ == "__main__":
    unittest.main()
