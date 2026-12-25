"""Tests for human/critic decision write-back into memory layers."""
import json
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE / "src"))

from memory_hub.core import hub_core  # noqa: E402
from memory_hub.managers import hub_review  # noqa: E402
from memory_hub.managers import hub_writeback  # noqa: E402


def make_db(td):
    import time

    db = hub_core.open_db(Path(td) / "w.db")
    db.execute(
        "insert into conversations(id,source,external_id,title,created_at,updated_at,msg_count,char_count,content_hash) "
        "values('c1','codex','e1','t',?,?,0,0,'')", (time.time(), time.time())
    )
    db.commit()
    hub_review.ensure_schema(db, commit=True)
    return db


class WritebackTest(unittest.TestCase):
    def test_human_confirm_profile_review_writes_state_and_change_log(self):
        with tempfile.TemporaryDirectory() as td, closing(make_db(td)) as db:
            item = hub_review.enqueue(db, "profile_review", "今天正式离职了",
                                      evidence={"support": [{"row_id": 7, "quote": "我今天正式离职了",
                                                             "conversation_id": "c1"}]})
            res = hub_review.answer(db, item, "confirm", note="已亲自核实")
            self.assertIn("memory_states:profile.verified_change", res["writes"])
            self.assertIn("state_change_log", res["writes"])
            st = db.execute("select value, source, quote, source_row_id from memory_states "
                            "where key='verified_change'").fetchone()
            self.assertEqual(st["value"], "今天正式离职了")
            self.assertEqual(st["source"], "human_confirmed")
            self.assertEqual(st["quote"], "我今天正式离职了")
            self.assertEqual(st["source_row_id"], 7)
            log = db.execute("select reason from state_change_log where key='verified_change'").fetchone()
            self.assertEqual(log["reason"], "已亲自核实")

    def test_human_reject_profile_review_logs_impact(self):
        with tempfile.TemporaryDirectory() as td, closing(make_db(td)) as db:
            item = hub_review.enqueue(db, "profile_review", "今天正式离职了")
            res = hub_review.answer(db, item, "reject", note="其实没有离职")
            self.assertIn("profile_impacts:rejected", res["writes"])
            self.assertEqual(db.execute("select count(*) from memory_states").fetchone()[0], 0)
            self.assertEqual(hub_review.pending(db), [])

    def test_human_confirm_low_confidence_event_upgrades_confidence(self):
        with tempfile.TemporaryDirectory() as td, closing(make_db(td)) as db:
            db.execute("insert into event_index(conversation_id,event,confidence) values('c1','可能换城市','low')")
            eid = db.execute("select last_insert_rowid()").fetchone()[0]
            db.commit()
            item = hub_review.enqueue(db, "low_confidence", "可能换城市",
                                      ref_table="event_index", ref_id=eid)
            res = hub_review.answer(db, item, "confirm")
            self.assertIn("event_index.confidence=high", res["writes"])
            self.assertEqual(db.execute("select confidence from event_index where id=?", (eid,)).fetchone()[0], "high")

    def test_critic_writeback_uses_critic_source(self):
        with tempfile.TemporaryDirectory() as td, closing(make_db(td)) as db:
            writes = hub_writeback.apply_decision(
                db,
                {"kind": "profile_review", "proposition": "昨天搬到了新住处",
                 "evidence": json.dumps({"valid_evidence": [{"row_id": 2, "quote": "昨天搬到了新住处"}]})},
                "confirm", source="critic_c", note="管理员C复核确认",
            )
            self.assertIn("memory_states:profile.verified_change", writes)
            st = db.execute("select source from memory_states where key='verified_change'").fetchone()
            self.assertEqual(st["source"], "critic_c")


if __name__ == "__main__":
    unittest.main()
