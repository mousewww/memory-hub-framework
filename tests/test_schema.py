"""Tests for additive schema bootstrap (safe on an existing production DB)."""
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE / "src"))

from memory_hub import hub_schema  # noqa: E402


class SchemaTest(unittest.TestCase):
    def test_existing_change_log_upgrades_before_index_creation(self):
        c = sqlite3.connect(":memory:")
        self.addCleanup(c.close)
        c.execute("create table state_change_log(id integer primary key, at real, quote text)")
        c.execute("insert into state_change_log values(1, 123, 'sample')")
        for _ in range(2):
            hub_schema.ensure_schema(c)
        self.assertEqual(c.execute("select quote,evidence_event_uid from state_change_log").fetchall(), [("sample", "")])
        self.assertEqual(c.execute("pragma index_info(idx_state_change_log_event)").fetchone()[2], "evidence_event_uid")

    def test_additive_and_idempotent(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "prod.db"
            c = sqlite3.connect(str(path))
            try:
                # Simulate an existing production DB with an actual row
                c.execute("""create table messages(
                    id integer primary key autoincrement,
                    conversation_id text not null,
                    external_id text not null,
                    seq integer not null,
                    role text not null,
                    created_at real,
                    body text not null,
                    is_noise integer not null default 0,
                    noise_kind text not null default ''
                )""")
                c.execute("insert into messages(conversation_id,external_id,seq,role,body) "
                          "values('c1','m1',0,'user','existing user fact')")
                c.commit()
                r1 = hub_schema.ensure_schema(c)
                self.assertEqual(r1["version"], hub_schema.SCHEMA_VERSION)
                self.assertNotIn("messages", r1["new_tables"])
                self.assertGreater(len(r1["new_tables"]), 5)
                self.assertEqual(c.execute("select body from messages where id=1").fetchone()[0],
                                 "existing user fact")
                self.assertEqual(c.execute("select value from schema_meta where key='version'").fetchone()[0],
                                 str(hub_schema.SCHEMA_VERSION))
                r2 = hub_schema.ensure_schema(c)
                self.assertEqual(r2["new_tables"], [])
                self.assertEqual(r2["previous_version"], hub_schema.SCHEMA_VERSION)
            finally:
                c.close()

    def test_creates_new_framework_tables(self):
        with tempfile.TemporaryDirectory() as td:
            c = sqlite3.connect(str(Path(td) / "fresh.db"))
            try:
                hub_schema.ensure_schema(c)
                tables = {r[0] for r in c.execute("select name from sqlite_master where type='table'")}
                for needed in ("user_endorsements", "pending_confirmations", "profile_impacts",
                               "recent_focus", "critic_runs", "growth_signals", "coord_events",
                               "schema_meta"):
                    self.assertIn(needed, tables)
            finally:
                c.close()


if __name__ == "__main__":
    unittest.main()
