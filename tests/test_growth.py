"""Tests for zero-effort growth signals (no manual labeling required)."""
import json
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE / "src"))

from memory_hub.core import hub_core  # noqa: E402
from memory_hub.managers import hub_growth  # noqa: E402
from memory_hub.managers import hub_review  # noqa: E402


def make_db(td):
    db = hub_core.open_db(Path(td) / "g.db")
    db.execute(
        "insert into conversations(id,source,external_id,title,created_at,updated_at,msg_count,char_count,content_hash) "
        "values('c1','codex','e1','t',?,?,0,0,'')", (time.time(), time.time())
    )
    db.commit()
    hub_review.ensure_schema(db, commit=True)
    hub_growth.ensure_schema(db, commit=True)
    return db


def add_msg(db, body, role="user"):
    cur = db.execute(
        "insert into messages(conversation_id,external_id,seq,role,created_at,body) values(?,?,?,?,?,?)",
        ("c1", f"e{db.execute('select count(*) from messages').fetchone()[0]+1}",
         db.execute("select count(*) from messages").fetchone()[0],
         role, time.time(), body),
    )
    db.commit()
    return cur.lastrowid


class GrowthTest(unittest.TestCase):
    def test_mcp_log_signals_and_idempotency(self):
        with tempfile.TemporaryDirectory() as td, closing(make_db(td)) as db:
            log = Path(td) / "mcp_calls.jsonl"
            now = time.strftime("%Y-%m-%d %H:%M:%S")
            lines = []
            for i in range(6):
                lines.append(json.dumps({"t": now, "tool": "memory_events", "ms": 420 + i,
                                         "ok": True, "zero": i < 3}, ensure_ascii=False))
            for i in range(4):
                lines.append(json.dumps({"t": now, "tool": "memory_recall", "ms": 15,
                                         "ok": True, "zero": False}, ensure_ascii=False))
            log.write_text("\n".join(lines) + "\n", encoding="utf-8")
            r1 = hub_growth.harvest_mcp_log(db, log)
            self.assertGreaterEqual(r1["emitted"], 3)
            kinds = {r[0] for r in db.execute("select kind from growth_signals")}
            self.assertIn("zero_hit_high", kinds)
            self.assertIn("slow_tool", kinds)
            self.assertIn("repeated_recall", kinds)
            r2 = hub_growth.harvest_mcp_log(db, log)
            self.assertEqual(r2["emitted"], 0)
            self.assertIn("zero_hit_high", hub_growth.digest(db))

    def test_natural_correction_and_high_value_arbitration(self):
        with tempfile.TemporaryDirectory() as td, closing(make_db(td)) as db:
            db.execute(
                "insert into memory_states(domain,key,value,stability,confidence,stated_at,effective_from,"
                "source,created_at,updated_at) values('career','company','在示例公司做销售','stable','high',"
                "?,?,'test',?,?)",
                (time.time(), time.time(), time.time(), time.time()),
            )
            db.commit()
            add_msg(db, "不对，我不是在示例公司做销售，上个月已经离职了")
            res = hub_growth.harvest_conversations(db)
            self.assertEqual(res["emitted"], 1)
            self.assertEqual(res["queued_reviews"], 1)
            kinds = [r[0] for r in db.execute("select kind from growth_signals")]
            self.assertIn("natural_correction", kinds)
            items = hub_review.pending(db)
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["kind"], "profile_review")
            # Growth itself never writes core facts
            has_log = db.execute("select 1 from sqlite_master where name='state_change_log'").fetchone()
            self.assertEqual(db.execute("select count(*) from state_change_log").fetchone()[0] if has_log else 0, 0)
            # Idempotent
            self.assertEqual(hub_growth.harvest_conversations(db)["emitted"], 0)

    def test_expire_old_reviews_and_eval_candidates(self):
        with tempfile.TemporaryDirectory() as td, closing(make_db(td)) as db:
            add_msg(db, "其实我记错了，不是这样")
            hub_growth.harvest_conversations(db)
            cand = hub_growth.eval_candidates(db)
            self.assertTrue(any(c["kind"] == "natural_correction" for c in cand))
            old = time.time() - 30 * 86400
            db.execute("update pending_confirmations set created_at=?", (old,))
            db.commit()
            self.assertGreaterEqual(hub_growth.expire_old_reviews(db, days=14), 0)
            self.assertEqual(hub_review.pending(db), [])


if __name__ == "__main__":
    unittest.main()
