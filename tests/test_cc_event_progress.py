"""Offline regression tests for crash-safe event extraction progress and state references."""
import datetime as _dt
import json
import sqlite3
import sys
import tempfile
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
from memory_hub.pipeline import state_maint  # noqa: E402
from memory_hub.pipeline.pipeline_common import event_backlog_cids  # noqa: E402


def _ts(year: int, month: int, day: int) -> float:
    return _dt.datetime(year, month, day, 12, 0, tzinfo=LOCAL_TZ).timestamp()


def _ev(event: str, quote: str, entities: list[str], status: str = "已入职") -> dict:
    return {"event": event, "entities": entities, "kind": "fact", "time": "", "status": status,
            "quote": quote, "seq_range": [0, 0], "confidence": "high"}


class EventProgressTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.db_path = Path(self.td.name) / "progress.db"
        raw = sqlite3.connect(self.db_path)
        raw.execute("pragma journal_mode=WAL")
        hub_schema.ensure_schema(raw)
        raw.close()
        self.db = connect(self.db_path)

    def tearDown(self):
        self.db.close()
        self.td.cleanup()

    def _add_conv(self, cid: str, body: str, ts: float, content_hash: str = "h1") -> int:
        self.db.execute(
            "insert into conversations(id,source,external_id,title,created_at,updated_at,msg_count,"
            "char_count,content_hash) values(?,?,?,?,?,?,?,?,?)",
            (cid, cid.split(":")[0], cid.split(":")[-1], "synthetic", ts, ts, 1, len(body), content_hash))
        self.db.execute(
            "insert into messages(conversation_id,external_id,seq,role,created_at,body) values(?,?,?,?,?,?)",
            (cid, "m0", 0, "user", ts, body))
        self.db.commit()
        return self.db.execute("select id from messages where conversation_id=?", (cid,)).fetchone()[0]

    def _build(self, cid: str, events: list[dict], failed: int = 0, errors: list[str] | None = None) -> dict:
        with mock.patch.object(event_store, "extract", return_value=(events, failed, errors or [])):
            return event_store.build(self.db, [(cid, "synthetic")], {"model": "test-model"}, force=True)

    def _active(self, cid: str):
        return self.db.execute(
            "select * from event_index where conversation_id=? and coalesce(lifecycle,'active')='active'",
            (cid,)).fetchall()

    def test_backfill_correction_retraction_and_idempotent_processing(self):
        cid = "cc:job"
        quote = "我2025年6月刚入职示例科技，做软件销售"
        self._add_conv(cid, quote, _ts(2025, 6, 15))
        ev1 = _ev("用户入职示例科技做软件销售", quote, ["示例科技"])
        st = self._build(cid, [ev1])
        self.assertEqual((st["conversations"], st["events"], st["versions"]), (1, 1, 1))
        old = self._active(cid)[0]
        self.assertTrue(old["event_uid"])
        v1 = self.db.execute("select version_id,event_count from event_versions where cid=?", (cid,)).fetchone()
        state1 = self.db.execute("select content_hash,version_id,events from event_conv_state where cid=?", (cid,)).fetchone()
        self.assertEqual((state1["content_hash"], state1["version_id"], state1["events"]), ("h1", v1["version_id"], 1))
        self.assertEqual(self.db.execute("select events from event_attempts where cid=?", (cid,)).fetchone()[0], 1)

        r1 = state_maint.maintain(self.db)
        self.assertEqual([c["type"] for c in r1["state_changes"]], ["onboarding"])
        self.assertEqual(self.db.execute("select count(*) from pending_confirmations").fetchone()[0], 0)
        first_log = self.db.execute(
            "select evidence_event_id,evidence_event_uid from state_change_log where change_type='onboarding' "
            "order by id limit 1").fetchone()
        self.assertEqual(first_log["evidence_event_id"], old["id"])
        self.assertEqual(first_log["evidence_event_uid"], old["event_uid"])

        # Re-extracting identical evidence is a no-op for rows, versions, state and confirmations.
        st_same = self._build(cid, [ev1])
        self.assertEqual((st_same["conversations"], st_same["events"], st_same["versions"]), (1, 1, 0))
        self.assertEqual(self.db.execute("select count(*) from event_index where conversation_id=?", (cid,)).fetchone()[0], 1)
        self.assertEqual(self.db.execute("select count(*) from event_versions where cid=?", (cid,)).fetchone()[0], 1)
        r_same = state_maint.maintain(self.db)
        self.assertEqual(r_same["state_changes"], [])
        self.assertFalse(r_same["l0_current_status"]["changed"])

        # A corrected extraction supersedes (never deletes/reuses) the old row.
        self.db.execute("update conversations set content_hash='h2' where id=?", (cid,))
        self.db.commit()
        ev2 = _ev("用户入职示例科技做运营", quote, ["示例科技"])
        st2 = self._build(cid, [ev2])
        self.assertEqual(st2["versions"], 1)
        old_row = self.db.execute("select * from event_index where id=?", (old["id"],)).fetchone()
        new_row = self._active(cid)[0]
        self.assertEqual(old_row["event"], "用户入职示例科技做软件销售")
        self.assertEqual(old_row["lifecycle"], "superseded")
        self.assertEqual(old_row["superseded_by"], new_row["event_uid"])
        self.assertNotEqual(new_row["id"], old["id"])
        self.assertEqual(new_row["event"], "用户入职示例科技做运营")
        self.assertIsNone(state_maint._resolve_active_event(
            self.db, {"seq": 0, "event_id": new_row["id"], "event_uid": old["event_uid"], "cid": cid}))

        r2 = state_maint.maintain(self.db)
        self.assertIn("conflict", [c["type"] for c in r2["state_changes"]])
        self.assertIn("onboarding", [c["type"] for c in r2["state_changes"]])
        comp = self.db.execute(
            "select value from memory_states where domain='career' and key='company' and valid_to is null").fetchone()
        # Extraction changed but the source did not: invented details must not become facts.
        self.assertIn("软件销售", comp[0])
        self.assertNotIn("运营", comp[0])
        conflicts = self.db.execute("select * from pending_confirmations where kind='conflict'").fetchall()
        self.assertEqual(len(conflicts), 1)
        ev_payload = json.loads(conflicts[0]["evidence"])
        self.assertEqual(ev_payload["event_id"], old["id"])
        self.assertEqual(ev_payload["event_uid"], old["event_uid"])
        old_log = self.db.execute(
            "select evidence_event_id,evidence_event_uid,quote from state_change_log "
            "where evidence_event_uid=? and change_type='onboarding'", (old["event_uid"],)).fetchone()
        self.assertEqual(old_log["evidence_event_id"], old["id"])
        # The old reference still resolves to the original event, never to the replacement.
        ref = self.db.execute(
            "select event,quote from event_index where id=? and event_uid=?",
            (old_log["evidence_event_id"], old_log["evidence_event_uid"])).fetchone()
        self.assertEqual(ref["event"], "用户入职示例科技做软件销售")
        hits = event_build.search_events(self.db, {"query": "示例科技", "limit": 5})["hits"]
        self.assertEqual([h["id"] for h in hits], [new_row["id"]])

        # Second pass and a repeated identical build add no state or confirmation.
        r3 = state_maint.maintain(self.db)
        self.assertEqual(r3["state_changes"], [])
        self.assertEqual(self.db.execute("select count(*) from pending_confirmations").fetchone()[0], 1)
        st_same2 = self._build(cid, [ev2])
        self.assertEqual(st_same2["versions"], 0)
        self.assertEqual(len(self._active(cid)), 1)
        self.assertEqual(self.db.execute("select count(*) from event_index where conversation_id=?", (cid,)).fetchone()[0], 2)

    def test_corrected_original_updates_current_once(self):
        cid = "cc:source_edit"
        quote = "我2025年6月刚入职示例科技，做软件销售"
        self._add_conv(cid, quote, _ts(2025, 6, 15))
        self._build(cid, [_ev(quote, quote, ["示例科技"])])
        state_maint.maintain(self.db)
        corrected = quote.replace("软件销售", "运营")
        self.db.execute("update messages set body=? where conversation_id=?", (corrected, cid))
        self.db.execute("update conversations set content_hash='h2' where id=?", (cid,))
        self.db.commit()
        self._build(cid, [_ev(corrected, corrected, ["示例科技"])])
        state_maint.maintain(self.db)
        current = self.db.execute("select value from memory_states where key='role' and valid_to is null").fetchall()
        self.assertEqual(len(current), 1)
        self.assertIn("运营", current[0][0])
        self.assertNotIn("软件销售", current[0][0])
        self.assertEqual(state_maint.maintain(self.db)["state_changes"], [])

    def test_partial_failure_keeps_old_version_and_retry_completes(self):
        cid = "cc:retry"
        quote = "我2025年6月刚入职示例科技，做软件销售"
        self._add_conv(cid, quote, _ts(2025, 6, 15))
        ev1 = _ev("用户入职示例科技做软件销售", quote, ["示例科技"])
        self._build(cid, [ev1])
        state_maint.maintain(self.db)
        old = self._active(cid)[0]
        old_version = self.db.execute("select version_id from event_conv_state where cid=?", (cid,)).fetchone()[0]

        self.db.execute("update conversations set content_hash='h2' where id=?", (cid,))
        self.db.commit()
        ev2 = _ev("用户入职示例科技做运营", quote, ["示例科技"])
        st = self._build(cid, [ev2], failed=2, errors=["chunk-2 timeout"])
        self.assertEqual(st["conversations"], 0)
        self.assertTrue(st["failed"])
        self.assertTrue(st["failed"][0]["partial"])
        self.assertEqual(st["failed"][0]["failed_chunks"], 2)
        self.assertEqual([r["id"] for r in self._active(cid)], [old["id"]])
        self.assertEqual(self.db.execute("select count(*) from event_versions where cid=?", (cid,)).fetchone()[0], 1)
        conv_state = self.db.execute("select content_hash,version_id from event_conv_state where cid=?", (cid,)).fetchone()
        self.assertEqual((conv_state["content_hash"], conv_state["version_id"]), ("h1", old_version))
        self.assertIn(cid, event_backlog_cids(self.db, 10))
        r_failed = state_maint.maintain(self.db)
        self.assertEqual(r_failed["state_changes"], [])
        self.assertEqual(self.db.execute("select count(*) from pending_confirmations").fetchone()[0], 0)

        st2 = self._build(cid, [ev2])
        self.assertEqual(st2["versions"], 1)
        self.assertNotIn(cid, event_backlog_cids(self.db, 10))
        new_rows = self._active(cid)
        self.assertEqual([r["event"] for r in new_rows], ["用户入职示例科技做运营"])
        old_after = self.db.execute("select lifecycle from event_index where id=?", (old["id"],)).fetchone()
        self.assertEqual(old_after["lifecycle"], "superseded")
        r2 = state_maint.maintain(self.db)
        self.assertIn("conflict", [c["type"] for c in r2["state_changes"]])
        self.assertEqual(self.db.execute("select count(*) from pending_confirmations").fetchone()[0], 1)
        r3 = state_maint.maintain(self.db)
        self.assertEqual(r3["state_changes"], [])

    def test_partial_failure_on_first_build_does_not_mark_progress(self):
        cid = "cc:firstfail"
        quote = "我2025年6月刚入职示例科技，做软件销售"
        self._add_conv(cid, quote, _ts(2025, 6, 15))
        ev1 = _ev("用户入职示例科技做软件销售", quote, ["示例科技"])
        st = self._build(cid, [ev1], failed=1, errors=["offline"])
        self.assertEqual(st["conversations"], 0)
        self.assertEqual(self.db.execute("select count(*) from event_index where conversation_id=?", (cid,)).fetchone()[0], 0)
        self.assertEqual(self.db.execute("select count(*) from event_conv_state where cid=?", (cid,)).fetchone()[0], 0)
        self.assertEqual(self.db.execute("select count(*) from event_attempts where cid=?", (cid,)).fetchone()[0], 0)
        self.assertIn(cid, event_backlog_cids(self.db, 10))
        st_retry = self._build(cid, [ev1])
        self.assertEqual((st_retry["conversations"], st_retry["events"]), (1, 1))
        self.assertNotIn(cid, event_backlog_cids(self.db, 10))

    def test_late_old_conversation_cannot_override_newer_state(self):
        new_cid, old_cid = "cc:new", "cc:old"
        new_quote = "我2025年6月刚入职新程科技，做销售"
        old_quote = "我2024年1月刚入职旧程科技，做销售"
        self._add_conv(new_cid, new_quote, _ts(2025, 6, 15))
        self._build(new_cid, [_ev("用户入职新程科技", new_quote, ["新程科技"])])
        state_maint.maintain(self.db)
        self._add_conv(old_cid, old_quote, _ts(2024, 1, 15))
        self._build(old_cid, [_ev("用户入职旧程科技", old_quote, ["旧程科技"])])
        res = state_maint.maintain(self.db)
        self.assertEqual(res["state_changes"], [])
        comp = self.db.execute(
            "select value from memory_states where domain='career' and key='company' and valid_to is null").fetchone()
        self.assertIn("新程科技", comp[0])
        self.assertNotIn("旧程科技", comp[0])


class EventSchemaMigrationTest(unittest.TestCase):
    def test_v1_upgrade_is_additive_and_does_not_replay_history(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "v1.db"
            raw = sqlite3.connect(path)
            raw.row_factory = sqlite3.Row
            raw.executescript("""
create table conversations(id text primary key, source text not null, external_id text not null,
  title text not null default '', url text default '', created_at real, updated_at real,
  msg_count integer not null default 0, char_count integer not null default 0, content_hash text not null default '');
create table messages(id integer primary key autoincrement, conversation_id text not null,
  external_id text not null, seq integer not null, role text not null, created_at real, body text not null,
  is_noise integer not null default 0, noise_kind text not null default '', unique(conversation_id,external_id));
create table event_index(id integer primary key, conversation_id text not null, event_time text,
  event text not null, entities text default '', status text default '', source text default '',
  quote text default '', row_ids text default '', confidence text default '', model text default '',
  created_at real, kind text default '', stated_at real, event_ts real);
create table v21_ops_state(name text primary key, value text, updated_at real);
""")
            raw.execute(
                "insert into conversations(id,source,external_id,title,created_at,updated_at,msg_count,content_hash)"
                " values('cc:old','cc','old','t',1700000000,1700000000,1,'h-old')")
            raw.execute("insert into messages(conversation_id,external_id,seq,role,created_at,body)"
                        " values('cc:old','m0',0,'user',1700000000,'刚入职示例科技，做销售')")
            raw.execute(
                "insert into event_index(id,conversation_id,event,entities,source,quote,row_ids,confidence,"
                "kind,stated_at) values(1,'cc:old','刚入职示例科技，做销售','[\"示例科技\"]','user',"
                "'刚入职示例科技，做销售','[1]','high','fact',1700000000)")
            raw.execute("insert into v21_ops_state(name,value,updated_at) values('last_state_event_id','1',1700000000)")
            raw.commit()
            res = hub_schema.ensure_schema(raw)
            self.assertEqual(res["version"], 2)
            row = raw.execute("select * from event_index where id=1").fetchone()
            self.assertEqual(row["event"], "刚入职示例科技，做销售")
            self.assertEqual(row["lifecycle"], "active")
            self.assertEqual(row["event_uid"], "")
            self.assertEqual(raw.execute("select count(*) from event_change_log").fetchone()[0], 0)
            self.assertEqual(raw.execute("select count(*) from memory_states").fetchone()[0], 0)
            self.assertEqual(
                raw.execute("select value from v21_ops_state where name='last_state_event_id'").fetchone()[0], "1")
            raw.close()

            with closing(connect(path)) as db:
                out = state_maint.maintain(db)
                self.assertEqual(out["state_changes"], [])
                self.assertEqual(db.execute("select count(*) from memory_states").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
