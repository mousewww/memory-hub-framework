"""Atomic ingest/review regression tests on throw-away SQLite databases."""
import contextlib
import gzip
import io
import json
import os
import sqlite3
import sys
import tempfile
import types
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE / "src"))

from memory_hub import hub_config  # noqa: E402
from memory_hub.core import hub_core, hub_ingest  # noqa: E402
from memory_hub.managers import hub_review, hub_wake  # noqa: E402
from memory_hub.pipeline import sync_cloud  # noqa: E402
from memory_hub.server import receive_snapshot  # noqa: E402

T0 = 1700000000.0


def _make_db(path: Path) -> None:
    with closing(hub_core.open_db(path)):
        pass


def _conv(src: str, ext: str, msgs: list, title: str = "t") -> list:
    return [src, ext, title, T0, T0 + 10, msgs]


def _endorse_msgs() -> list:
    return [
        ["u1", 0, "user", T0, "我今天不太开心"],
        ["a1", 1, "assistant", T0 + 1, "你是不是因为最近工作上的事不开心？"],
        ["u2", 2, "user", T0 + 2, "对啊对啊，就是这样"],
    ]


def _endorse_conv() -> list:
    return _conv("codex", "c1", _endorse_msgs())


def _invalid_conv() -> list:
    return _conv("codex", "bad", [["m1", 0, "user", None, ""]])


def _batch(convs: list, coverage: dict, parent: str = "", version: int = 2) -> dict:
    return {"v": version, "parent": parent, "conversations": convs, "coverage": coverage}


class AtomicIngestTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)
        self.db_path = self.root / "hub.db"
        _make_db(self.db_path)

    def tearDown(self):
        self.td.cleanup()

    def _counts(self) -> dict:
        tables = ("conversations", "messages", "l2_digests", "hub_digest_log", "hub_versions",
                  "user_endorsements", "pending_confirmations", "hub_sources", "hub_receipts")
        with closing(hub_ingest.connect(self.db_path)) as db:
            hub_review.ensure_schema(db)
            return {t: db.execute(f"select count(*) from {t}").fetchone()[0] for t in tables}

    def test_second_conversation_invalid_rolls_back_first_with_endorsement(self):
        payload = _batch([_endorse_conv(), _invalid_conv()], {"codex": [2, T0]})
        with self.assertRaises(ValueError):
            hub_ingest.ingest_batch(payload, "b1", self.db_path)
        self.assertTrue(all(v == 0 for v in self._counts().values()), self._counts())

    def test_failed_batch_retry_same_ident_succeeds_then_replays(self):
        bad = _batch([_endorse_conv(), _invalid_conv()], {"codex": [2, T0]})
        with self.assertRaises(ValueError):
            hub_ingest.ingest_batch(bad, "b1", self.db_path)
        self.assertTrue(all(v == 0 for v in self._counts().values()))
        good = _batch([_endorse_conv()], {"codex": [1, T0]})
        stats = hub_ingest.ingest_batch(good, "b1", self.db_path)
        self.assertEqual(stats["new_rows"], 3)
        self.assertEqual(stats["new_sessions"], 1)
        self.assertEqual(stats["endorsements"], 1)
        self.assertEqual(stats["delta_conversations"], 1)
        counts = self._counts()
        self.assertEqual(counts["messages"], 3)
        self.assertEqual(counts["user_endorsements"], 1)
        self.assertEqual(counts["pending_confirmations"], 1)
        self.assertEqual(counts["hub_receipts"], 1)
        replay = hub_ingest.ingest_batch(good, "b1", self.db_path)
        self.assertTrue(replay.get("replay"))
        self.assertEqual(replay["new_rows"], 0)
        self.assertEqual(self._counts(), counts)

    def test_conflict_versions_roll_back_with_failed_batch(self):
        base = _batch([_endorse_conv()], {"codex": [1, T0]})
        hub_ingest.ingest_batch(base, "b1", self.db_path)
        changed = [
            ["u1", 0, "user", T0, "我今天不太开心（修订）"],
            ["a1", 1, "assistant", T0 + 1, "你是不是因为最近工作上的事不开心？"],
            ["u2", 2, "user", T0 + 2, "对啊对啊，就是这样"],
            ["u3", 3, "user", T0 + 3, "再补充一句"],
        ]
        before = self._counts()
        bad = _batch([_conv("codex", "c1", changed), _invalid_conv()], {"codex": [2, T0]}, parent="b1")
        with self.assertRaises(ValueError):
            hub_ingest.ingest_batch(bad, "b2", self.db_path)
        self.assertEqual(self._counts(), before)
        stats = hub_ingest.ingest_batch(
            _batch([_conv("codex", "c1", changed)], {"codex": [1, T0]}, parent="b1"), "b2", self.db_path
        )
        self.assertEqual(stats["conflicts"], 1)
        self.assertEqual(stats["new_conflicts"], 1)
        self.assertEqual(stats["new_rows"], 1)
        with closing(hub_ingest.connect(self.db_path)) as db:
            reviews = dict(db.execute("select review, count(*) from hub_versions group by review"))
            self.assertEqual(reviews, {"baseline": 1, "pending": 1})

    def test_coverage_failure_rolls_back_sources_and_messages(self):
        payload = _batch([_endorse_conv()], {"codex": [1, T0], "chatgpt": [0, T0]})
        with self.assertRaises(ValueError):
            hub_ingest.ingest_batch(payload, "b1", self.db_path)
        self.assertTrue(all(v == 0 for v in self._counts().values()))

    def test_parent_receipt_mismatch_rolls_back(self):
        payload = _batch([_endorse_conv()], {"codex": [1, T0]}, parent="missing")
        with self.assertRaises(ValueError):
            hub_ingest.ingest_batch(payload, "b1", self.db_path)
        self.assertTrue(all(v == 0 for v in self._counts().values()))

    def test_endorsement_scan_failure_aborts_whole_batch(self):
        payload = _batch([_endorse_conv()], {"codex": [1, T0]})
        with mock.patch("memory_hub.managers.hub_review.scan_conversation",
                        side_effect=RuntimeError("scan boom")):
            with self.assertRaises(RuntimeError):
                hub_ingest.ingest_batch(payload, "b1", self.db_path)
        self.assertTrue(all(v == 0 for v in self._counts().values()))

    def test_incremental_append_dedups_endorsement_and_keeps_receipt(self):
        hub_ingest.ingest_batch(_batch([_endorse_conv()], {"codex": [1, T0]}), "b1", self.db_path)
        msgs = _endorse_msgs() + [["u3", 3, "user", T0 + 3, "再补充一条"]]
        stats = hub_ingest.ingest_batch(
            _batch([_conv("codex", "c1", msgs)], {"codex": [1, T0]}, parent="b1"), "b2", self.db_path
        )
        self.assertEqual(stats["new_rows"], 1)
        self.assertEqual(stats["same"], 3)
        self.assertEqual(stats["endorsements"], 0)
        counts = self._counts()
        self.assertEqual(counts["messages"], 4)
        self.assertEqual(counts["user_endorsements"], 1)
        self.assertEqual(counts["pending_confirmations"], 1)
        self.assertEqual(counts["hub_receipts"], 2)

    def test_standalone_review_calls_persist_and_respect_caller_transaction(self):
        with closing(hub_ingest.connect(self.db_path)) as db:
            hub_review.ensure_schema(db)
            db.execute(
                "insert into conversations(id,source,external_id,title,created_at,updated_at,"
                "msg_count,char_count,content_hash) values('codex:c1','codex','c1','t',?,?,3,0,'')",
                (T0, T0 + 2),
            )
            db.executemany(
                "insert into messages(conversation_id,external_id,seq,role,created_at,body) values(?,?,?,?,?,?)",
                [("codex:c1", m[0], m[1], m[2], m[3], m[4]) for m in _endorse_msgs()],
            )
            db.commit()
            found = hub_review.scan_conversation(db, "codex:c1")
            self.assertEqual(len(found), 1)
        with closing(hub_ingest.connect(self.db_path)) as db:
            self.assertEqual(db.execute("select count(*) from user_endorsements").fetchone()[0], 1)
            self.assertEqual(db.execute("select count(*) from pending_confirmations").fetchone()[0], 1)
            self.assertIsNotNone(hub_review.enqueue(db, "profile_review", "独立入队"))
        with closing(hub_ingest.connect(self.db_path)) as db:
            self.assertEqual(
                db.execute("select count(*) from pending_confirmations where proposition='独立入队'").fetchone()[0], 1
            )
            db.execute("begin immediate")
            self.assertIsNotNone(hub_review.enqueue(db, "profile_review", "回滚入队"))
            db.rollback()
            self.assertEqual(
                db.execute("select count(*) from pending_confirmations where proposition='回滚入队'").fetchone()[0], 0
            )
        with closing(hub_ingest.connect(self.db_path)) as db:
            db.execute(
                "insert into messages(conversation_id,external_id,seq,role,created_at,body) "
                "values('codex:c1','a2',3,'assistant',?,'你是不是想换个城市？')", (T0 + 10,)
            )
            uid = db.execute(
                "insert into messages(conversation_id,external_id,seq,role,created_at,body) "
                "values('codex:c1','u4',4,'user',?,'没错')", (T0 + 11,)
            ).lastrowid
            db.commit()
            self.assertIsNotNone(hub_review.record_endorsement(db, "codex:c1", uid, "没错"))
        with closing(hub_ingest.connect(self.db_path)) as db:
            self.assertEqual(db.execute("select count(*) from user_endorsements").fetchone()[0], 2)
            db.execute(
                "insert into messages(conversation_id,external_id,seq,role,created_at,body) "
                "values('codex:c1','a3',5,'assistant',?,'你是不是在考虑搬家？')", (T0 + 20,)
            )
            uid = db.execute(
                "insert into messages(conversation_id,external_id,seq,role,created_at,body) "
                "values('codex:c1','u5',6,'user',?,'是的')", (T0 + 21,)
            ).lastrowid
            db.commit()
            db.execute("begin immediate")
            self.assertIsNotNone(hub_review.record_endorsement(db, "codex:c1", uid, "是的"))
            db.rollback()
            self.assertEqual(db.execute("select count(*) from user_endorsements").fetchone()[0], 2)

    def test_sync_cloud_cursor_rolls_back_with_failed_merge(self):
        cloud = self.root / "cloud-state.db"
        raw = sqlite3.connect(cloud)
        raw.executescript(
            "create table sessions(id text, title text, started_at real, ended_at real);"
            "create table messages(id text, session_id text, role text, timestamp real, content text);"
        )
        raw.execute("insert into sessions values('s1','t1',1700000000,1700000001)")
        raw.execute("insert into sessions values('s2','t2',1700000002,1700000003)")
        raw.execute("insert into messages values('m1','s1','user',1700000000,'第一会话正常消息')")
        raw.execute("insert into messages values('m2','s2','user',1700000002,'第二会话重复一')")
        raw.execute("insert into messages values('m2','s2','assistant',1700000003,'第二会话重复二')")
        raw.commit()
        raw.close()
        with closing(hub_ingest.connect(self.db_path)) as db:
            with self.assertRaises(ValueError):
                with db:
                    db.execute("begin immediate")
                    sync_cloud.run(db, cloud, "cloud-main")
            self.assertEqual(db.execute("select count(*) from messages").fetchone()[0], 0)
            self.assertEqual(db.execute("select count(*) from conversations").fetchone()[0], 0)
            self.assertEqual(db.execute("select count(*) from l2_digests").fetchone()[0], 0)
            self.assertEqual(db.execute("select count(*) from sync_cursors").fetchone()[0], 0)


class SnapshotWakeTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)
        self.db_path = self.root / "hub.db"
        _make_db(self.db_path)

    def tearDown(self):
        self.td.cleanup()

    def _call_receive(self, payload: dict) -> mock.Mock:
        body = gzip.compress(json.dumps(payload, ensure_ascii=False).encode("utf-8"), mtime=0)
        stdin = types.SimpleNamespace(buffer=io.BufferedReader(io.BytesIO(b"MH2D\n" + body)))
        with mock.patch.object(sys, "stdin", stdin), \
             mock.patch.dict(os.environ, {"SSH_ORIGINAL_COMMAND": "memory-hub-upload"}), \
             mock.patch.object(hub_config, "LOCK_PATH", self.root / ".sync.lock"), \
             mock.patch.object(receive_snapshot, "ingest_batch",
                               side_effect=lambda p, sha: hub_ingest.ingest_batch(p, sha, self.db_path)), \
             mock.patch.object(hub_wake, "on_ingest") as wake, \
             contextlib.redirect_stdout(io.StringIO()):
            receive_snapshot.receive()
        return wake

    def test_snapshot_wakes_only_when_new_data_persisted(self):
        payload = _batch([_endorse_conv()], {"codex": [1, T0]})
        self.assertEqual(self._call_receive(payload).call_count, 1)
        self.assertEqual(self._call_receive(payload).call_count, 0)
        same_content = _batch([_endorse_conv()], {"codex": [2, T0]})
        self.assertEqual(self._call_receive(same_content).call_count, 0)

    def test_wake_count_ignores_boolean_flags(self):
        with mock.patch.object(hub_wake, "mark_pending") as mark, \
             mock.patch.object(hub_wake, "wake_runner", return_value=True):
            hub_wake.on_ingest({"replay": True, "new_rows": 0})
        mark.assert_called_once_with(reason="ingest", count=0)


if __name__ == "__main__":
    unittest.main()
