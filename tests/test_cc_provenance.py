"""Offline regression tests for CC message provenance and personal-evidence gates."""
import collections
import hashlib
import importlib.util
import json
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

from memory_hub import hub_schema  # noqa: E402
from memory_hub.core import fast_read, hub_ingest, hub_recall, provenance  # noqa: E402
from memory_hub.core import memory_tree  # noqa: E402
from memory_hub.events import event_build, event_search, event_store  # noqa: E402
from memory_hub.managers import hub_review  # noqa: E402
from memory_hub.core import source_adapters
cc_sync = source_adapters.load_module("examples/adapters/claude_code/cc_sync.py")
snapshot_cc = source_adapters.load_module("examples/adapters/claude_code/snapshot_cc.py")
import migrate_cc_provenance as migrate  # noqa: E402


def _schema_db(path: Path):
    raw = sqlite3.connect(path)
    hub_schema.ensure_schema(raw)
    raw.commit()
    raw.close()
    return hub_ingest.connect(path)


def _meta(ps, to, ep):
    return {"prompt_source": ps, "turn_origin": to, "entrypoint": ep, "transport": ep}


class ClassificationTest(unittest.TestCase):
    def test_precedence_and_uncertain_mobile(self):
        c = provenance.classify_values
        # Even with promptSource=sdk, turnOrigin=human on VS Code is the owner.
        self.assertEqual(c("sdk", "human", "claude-vscode"), provenance.HUMAN_EXPLICIT)
        # SDK CLI / TS / agent-vscode routing is programmatic, never human.
        self.assertEqual(c("sdk", "sdk", "sdk-cli"), provenance.PROGRAMMATIC)
        self.assertEqual(c("sdk-ts", "sdk", "sdk-ts"), provenance.PROGRAMMATIC)
        self.assertEqual(c("sdk", "sdk", "claude-vscode"), provenance.PROGRAMMATIC)
        # System outranks everything, including a human-looking field.
        self.assertEqual(c("system", "task_notification", "claude-vscode"), provenance.SYSTEM)
        self.assertEqual(c("sdk", "human", "sdk-cli"), provenance.PROGRAMMATIC)
        # Mobile/bridge without explicit human metadata is plausible human -> unknown.
        self.assertEqual(c("sdk", "sdk", "remote_mobile"), provenance.UNKNOWN)
        self.assertEqual(c("missing", "missing", "claude-vscode"), provenance.UNKNOWN)
        self.assertEqual(c("sdk", "", ""), provenance.UNKNOWN)
        self.assertEqual(provenance.normalize_metadata({"prompt_source":"sdk","entrypoint":"sdk-cli","provenance":"human_explicit"})["provenance"], provenance.PROGRAMMATIC)
        self.assertEqual(provenance.normalize_metadata({"provenance":"human_explicit"})["provenance"], provenance.UNKNOWN)
        # Explicit human on mobile is still explicit human (non SDK CLI).
        self.assertEqual(c("sdk", "human", "remote_mobile"), provenance.HUMAN_EXPLICIT)
        # A generic terminal entrypoint is not an SDK CLI agent marker.
        self.assertEqual(c("sdk", "human", "cli"), provenance.HUMAN_EXPLICIT)
        self.assertEqual(c("", "", "cli"), provenance.UNKNOWN)


class CcSyncProvenanceTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)
        self.projects = self.root / "projects"
        self.projects.mkdir()
        self.db_path = self.root / "hub.db"
        self.db = _schema_db(self.db_path)

    def tearDown(self):
        self.db.close()
        self.td.cleanup()

    def _write(self, name, records):
        slug = self.projects / "proj"
        slug.mkdir(exist_ok=True)
        p = slug / name
        p.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records), encoding="utf-8")
        return p

    def test_extract_and_persist_provenance_without_altering_identity(self):
        self._write("s1.jsonl", [
            {"type": "user", "uuid": "h1", "sessionId": "s1", "timestamp": "2026-12-25T10:00:00Z",
             "promptSource": "sdk", "turnOrigin": "human", "entrypoint": "claude-vscode",
             "message": {"role": "user", "content": "我本人确认入职示例公司"}},
            {"type": "user", "uuid": "p1", "sessionId": "s1", "timestamp": "2026-12-25T10:00:01Z",
             "promptSource": "sdk", "turnOrigin": "sdk", "entrypoint": "sdk-cli",
             "message": {"role": "user", "content": "Agent任务：把计划写入示例项目"}},
            {"type": "user", "uuid": "m1", "sessionId": "s1", "timestamp": "2026-12-25T10:00:02Z",
             "promptSource": "sdk", "turnOrigin": "sdk", "entrypoint": "remote_mobile",
             "message": {"role": "user", "content": "手机桥接输入待核"}},
            {"type": "user", "uuid": "y1", "sessionId": "s1", "timestamp": "2026-12-25T10:00:03Z",
             "promptSource": "system", "turnOrigin": "task_notification", "entrypoint": "claude-vscode",
             "message": {"role": "user", "content": "后台任务通知正文"}},
            {"type": "assistant", "uuid": "a1", "sessionId": "s1", "timestamp": "2026-12-25T10:00:04Z",
             "promptSource": "sdk", "turnOrigin": "human", "entrypoint": "claude-vscode",
             "message": {"role": "assistant", "content": [{"type": "text", "text": "好的，已处理"}]}},
        ])
        stats = cc_sync.run(projects=self.projects, db=self.db)
        self.assertEqual(stats["new_rows"], 5)
        rows = self.db.execute(
            "select external_id,role,body,provenance,prompt_source,turn_origin,entrypoint,transport "
            "from messages where conversation_id='claude-code:s1' order by seq").fetchall()
        by = {r["external_id"]: r for r in rows}
        self.assertEqual(by["h1"]["provenance"], provenance.HUMAN_EXPLICIT)
        self.assertEqual(by["p1"]["provenance"], provenance.PROGRAMMATIC)
        self.assertEqual(by["p1"]["entrypoint"], "sdk-cli")
        self.assertEqual(by["m1"]["provenance"], provenance.UNKNOWN)
        self.assertEqual(by["y1"]["provenance"], provenance.SYSTEM)
        self.assertEqual(by["a1"]["provenance"], provenance.ASSISTANT)
        # Text/id/order preserved; no machine filter regression for assistant text.
        self.assertEqual(by["a1"]["body"], "好的，已处理")
        # Legacy 5-field merge for CC defaults to unknown, not human.
        stats2 = collections.Counter()
        hub_ingest.merge(self.db, "claude-code", "legacy", "t", 1.0, 2.0,
                         [("old1", 0, "user", 1.0, "旧记录正文")], "b-legacy", stats2)
        self.db.commit()
        pv = self.db.execute("select provenance from messages where external_id='old1'").fetchone()[0]
        self.assertEqual(pv, provenance.UNKNOWN)


class EvidenceGateTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)
        self.db_path = self.root / "hub.db"
        self.db = _schema_db(self.db_path)
        self.db.execute("insert into conversations(id,source,external_id,title,created_at,updated_at,"
                        "msg_count,char_count,content_hash) values(?,?,?,?,?,?,?,?,?)",
                        ("claude-code:mix", "claude-code", "mix", "混合", 1.0, 2.0, 0, 0, "h"))
        self.ids = {}
        for mid, role, body, meta in [
            ("h1", "user", "我上周面试通过了示例公司", _meta("sdk", "human", "claude-vscode")),
            ("p1", "user", "请把示例公司计划标记为已决策", _meta("sdk", "sdk", "sdk-cli")),
            ("u1", "user", "手机桥接说准备搬家", _meta("sdk", "sdk", "remote_mobile")),
            ("s1", "user", "系统通知：任务完成", _meta("system", "task_notification", "claude-vscode")),
            ("a1", "assistant", "AI分析：建议入职", _meta("sdk", "sdk", "sdk-cli")),
        ]:
            self.db.execute(
                "insert into messages(conversation_id,external_id,seq,role,created_at,body,is_noise,noise_kind,"
                "provenance,provenance_source,prompt_source,turn_origin,entrypoint,transport) "
                "values(?,?,?,?,?,?,0,'',?,?,?,?,?,?)",
                ("claude-code:mix", mid, len(self.ids), role, 100.0 + len(self.ids), body,
                 provenance.normalize_metadata(meta)["provenance"] if role != "assistant" else provenance.ASSISTANT,
                 "metadata", meta["prompt_source"], meta["turn_origin"], meta["entrypoint"], meta["transport"]))
            self.ids[mid] = self.db.execute("select last_insert_rowid()").fetchone()[0]
        self.db.commit()

    def tearDown(self):
        self.db.close()
        self.td.cleanup()

    def _ev(self, event, quote, kind="fact"):
        return {"event": event, "entities": ["示例公司"], "kind": kind, "time": "", "status": "",
                "quote": quote, "seq_range": [0, 4], "confidence": "high"}

    def test_human_allowed_agent_fact_and_system_blocked_unknown_pending(self):
        events = [
            self._ev("本人面试通过", "我上周面试通过了示例公司", "result"),
            self._ev("Agent计划被误标为本人决策", "请把示例公司计划标记为已决策", "decision"),
            self._ev("未知桥接准备搬家", "手机桥接说准备搬家", "fact"),
            self._ev("系统通知任务完成", "系统通知：任务完成", "fact"),
        ]
        with mock.patch.object(event_store, "extract", return_value=(events, 0, [])):
            stats = event_store.build(self.db, [("claude-code:mix", "混合")], {"model": "fake"}, force=True)
        self.assertEqual(stats["events"], 2)  # human + pending unknown; mislabeled prog/system dropped
        active = self.db.execute(
            "select event,source,kind,evidence_provenance,review_status,lifecycle from event_index "
            "where conversation_id='claude-code:mix' and coalesce(lifecycle,'active')='active'").fetchall()
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0]["event"], "本人面试通过")
        self.assertEqual(active[0]["evidence_provenance"], provenance.HUMAN_EXPLICIT)
        self.assertEqual(active[0]["review_status"], "confirmed_human")
        pending = self.db.execute(
            "select event,lifecycle,review_status,evidence_provenance from event_index "
            "where conversation_id='claude-code:mix' and lifecycle='pending_review'").fetchall()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["evidence_provenance"], provenance.UNKNOWN)
        # Default personal event search only returns confirmed human evidence.
        res = event_search.search_events(self.db, {"query": "面试 示例公司", "limit": 10})
        self.assertEqual([h["event"] for h in res["hits"]], ["本人面试通过"])
        self.assertEqual(res["hits"][0]["provenance"], provenance.HUMAN_EXPLICIT)
        # Agent instructions never became facts/decisions in event_index.
        all_ev = self.db.execute("select event from event_index").fetchall()
        self.assertFalse(any("Agent计划" in r[0] or "系统通知" in r[0] for r in all_ev))
        # Explicit review view can surface the pending unknown item, labelled non-personal.
        pending_hits = event_search.search_events(
            self.db, {"query": "搬家 手机桥接", "limit": 10, "include_review": True})["hits"]
        pending_ids = [h["event"] for h in pending_hits]
        self.assertIn("未知桥接准备搬家", pending_ids)
        ph = next(h for h in pending_hits if h["event"] == "未知桥接准备搬家")
        self.assertEqual(ph["provenance"], provenance.UNKNOWN)
        self.assertFalse(ph["personal_evidence"])
        self.assertNotIn("未知桥接准备搬家", [
            h["event"] for h in event_search.search_events(self.db, {"query": "搬家 手机桥接", "limit": 10})["hits"]])

    def test_confirmation_and_critic_paths_ignore_nonhuman_sources(self):
        from memory_hub.managers import hub_critic, hub_state_policy
        human = self.ids["h1"]
        prog = self.ids["p1"]
        unknown = self.ids["u1"]
        self.assertIsNotNone(hub_state_policy.verify_quote(
            self.db, "claude-code:mix", [human], "我上周面试通过了示例公司"))
        self.assertIsNone(hub_state_policy.verify_quote(
            self.db, "claude-code:mix", [prog], "请把示例公司计划标记为已决策"))
        self.assertIsNone(hub_state_policy.verify_quote(
            self.db, "claude-code:mix", [unknown], "手机桥接说准备搬家"))
        verified = hub_critic.verify_quotes(self.db, [
            {"row_id": human, "quote": "我上周面试通过了示例公司"},
            {"row_id": prog, "quote": "请把示例公司计划标记为已决策"},
        ])
        self.assertEqual([r["row_id"] for r in verified], [human])
        scanned = hub_critic._scan_user_rows(self.db, ["claude-code:mix"], 50)
        self.assertEqual([r["id"] for r in scanned], [human])

    def test_growth_scan_ignores_programmatic_corrections(self):
        td = tempfile.TemporaryDirectory()
        db = _schema_db(Path(td.name) / "hub.db")
        try:
            from memory_hub.managers import hub_growth
            cid = "claude-code:g"
            db.execute("insert into conversations(id,source,external_id,title,created_at,updated_at,"
                       "msg_count,char_count,content_hash) values(?,?,?,?,?,?,?,?,?)",
                       (cid, "claude-code", "g", "纠正", 1.0, 2.0, 0, 0, "h"))
            db.execute("insert into messages(conversation_id,external_id,seq,role,created_at,body,is_noise,"
                       "provenance) values(?,?,?,?,?,?,0,?)",
                       (cid, "p1", 0, "user", 10.0, "不对，我不是在示例公司做销售，上个月已经离职了",
                        provenance.PROGRAMMATIC))
            db.execute("insert into messages(conversation_id,external_id,seq,role,created_at,body,is_noise,"
                       "provenance) values(?,?,?,?,?,?,0,?)",
                       (cid, "h1", 1, "user", 11.0, "不对，我已经搬去新城市了", provenance.HUMAN_EXPLICIT))
            db.commit()
            hub_growth.ensure_schema(db, commit=True)
            res = hub_growth.harvest_conversations(db)
            self.assertEqual(res["emitted"], 1)
            rows = db.execute("select detail from growth_signals where kind='natural_correction'").fetchall()
            details = [json.loads(r[0]) for r in rows]
            self.assertEqual(len(details), 1)
            self.assertEqual(details[0]["row_id"], db.execute(
                "select id from messages where external_id='h1'").fetchone()[0])
        finally:
            db.close()
            td.cleanup()

    def test_fast_read_and_l2_mark_provenance(self):
        txt = fast_read.search_exact(self.db, {"query": "示例公司", "limit": 10})
        self.assertIn("programmatic(非本人陈述)", txt)
        dd = fast_read.drilldown_conversation(self.db, "claude-code:mix")
        self.assertIn("来源标注", dd)
        self.assertIn("programmatic", dd)
        row = fast_read.read_original(self.db, {"row_id": self.ids["p1"]})
        self.assertEqual(row["provenance"], provenance.PROGRAMMATIC)
        self.assertFalse(row["personal_evidence"])
        # user_words excludes agent/system/unknown and keeps human words.
        uw = hub_recall.user_words(self.db, {"query": "示例公司"})
        self.assertEqual([h["row_id"] for h in uw["hits"]], [self.ids["h1"]])
        # L2 digest text gets a provenance annotation when it contains non-human CC input.
        self.db.execute("insert into l2_digests(conversation_id,source,title,summary,decisions,entities,tags,"
                        "updated_at,source_hash,distill_mode,model) values(?,?,?,?,?,?,?,?,?,?,?)",
                        ("claude-code:mix", "claude-code", "混合会话", "用户计划入职示例公司",
                         "决定入职示例公司", "", "", 100.0, "h", "llm", "fake"))
        self.db.commit()
        rec = hub_recall.recall_memory(self.db, "示例公司", layers="L2", max_chars=2000)
        self.assertIn("来源标注", rec)
        self.assertIn("程序/Agent任务指令", rec)
        # Memory tree leaf labels non-human content too (no hard-coded event counts).
        memory_tree.build(self.db, db_path=self.db_path)
        leaf = self.db.execute("select summary from memory_nodes where kind='leaf' limit 1").fetchone()
        self.assertIn("来源标注", leaf[0])


class EndorsementProvenanceTest(unittest.TestCase):
    def test_only_explicit_human_cc_message_can_endorse(self):
        td = tempfile.TemporaryDirectory()
        db = _schema_db(Path(td.name) / "hub.db")
        try:
            cid = "claude-code:endorse"
            db.execute("insert into conversations(id,source,external_id,title,created_at,updated_at,"
                       "msg_count,char_count,content_hash) values(?,?,?,?,?,?,?,?,?)",
                       (cid, "claude-code", "endorse", "确认测试", 1.0, 2.0, 0, 0, "h"))
            rows = [
                ("a1", "assistant", "你可能是要换工作吗？", provenance.ASSISTANT),
                ("h1", "user", "是的", provenance.HUMAN_EXPLICIT),
                ("p1", "user", "是的", provenance.PROGRAMMATIC),
                ("u1", "user", "是的", provenance.UNKNOWN),
            ]
            ids = {}
            for i, (mid, role, body, pv) in enumerate(rows):
                db.execute("insert into messages(conversation_id,external_id,seq,role,created_at,body,"
                           "is_noise,noise_kind,provenance) values(?,?,?,?,?,?,0,'',?)",
                           (cid, mid, i, role, 100.0 + i, body, pv))
                ids[mid] = db.execute("select last_insert_rowid()").fetchone()[0]
            db.commit()
            found = hub_review.scan_conversation(db, cid)
            self.assertEqual([x["endorsement_id"] for x in found], [1])
            saved = db.execute("select user_row_id from user_endorsements").fetchall()
            self.assertEqual([r[0] for r in saved], [ids["h1"]])
            pending = db.execute("select kind from pending_confirmations").fetchall()
            self.assertEqual([r[0] for r in pending], ["endorsement"])
        finally:
            db.close()
            td.cleanup()


    def test_collect_signals_skips_nonhuman_and_inactive_events(self):
        td = tempfile.TemporaryDirectory()
        db = _schema_db(Path(td.name) / "hub.db")
        try:
            db.execute("insert into conversations(id,source,external_id,title,created_at,updated_at,"
                       "msg_count,char_count,content_hash) values('claude-code:s','claude-code','s','t',1,2,0,0,'h')")
            db.execute("insert into event_index(conversation_id,event,confidence,evidence_provenance,lifecycle) "
                       "values('claude-code:s','普通低置信事件','low','', 'active')")
            db.execute("insert into event_index(conversation_id,event,confidence,evidence_provenance,lifecycle) "
                       "values('claude-code:s','程序指令不得入队','low','programmatic','active')")
            db.execute("insert into event_index(conversation_id,event,confidence,evidence_provenance,lifecycle) "
                       "values('claude-code:s','隔离未知事件','low','unknown','quarantined')")
            db.execute("insert into event_index(conversation_id,event,confidence,evidence_provenance,lifecycle) "
                       "values('claude-code:s','待核未知事件','low','unknown','pending_review')")
            db.commit()
            res = hub_review.collect_signals(db)
            self.assertEqual(res["enqueued"], 1)
            props = [r["proposition"] for r in hub_review.pending(db)]
            self.assertEqual(props, ["普通低置信事件"])
        finally:
            db.close()
            td.cleanup()


class ProvenanceScopeTest(unittest.TestCase):
    def test_pure_human_cc_conversation_has_no_nonhuman_warning(self):
        from memory_hub.core import memory_tree
        from memory_hub.llm import llm_transcript
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "hub.db"
            raw = sqlite3.connect(path)
            hub_schema.ensure_schema(raw)
            raw.commit()
            raw.close()
            db = hub_ingest.connect(path)
            try:
                cid = "claude-code:pure"
                db.execute("insert into conversations(id,source,external_id,title,created_at,updated_at,"
                           "msg_count,char_count,content_hash) values(?,?,?,?,?,?,?,?,?)",
                           (cid, "claude-code", "pure", "纯本人", 1.0, 2.0, 0, 0, "h"))
                db.execute("insert into messages(conversation_id,external_id,seq,role,created_at,body,"
                           "is_noise,provenance) values(?,?,?,?,?,?,0,?)",
                           (cid, "h1", 0, "user", 10.0, "我本人确认入职示例公司", provenance.HUMAN_EXPLICIT))
                db.execute("insert into messages(conversation_id,external_id,seq,role,created_at,body,"
                           "is_noise,provenance) values(?,?,?,?,?,?,0,?)",
                           (cid, "a1", 1, "assistant", 11.0, "收到", provenance.ASSISTANT))
                db.commit()
                summary = provenance.conversation_summary(db, cid)
                self.assertEqual(summary["status"], "human")
                self.assertEqual(summary["note"], "")
                self.assertEqual(provenance.label_suffix(db, cid, "claude-code"), "")
                msgs = [{"role": "user", "body": "我本人确认入职示例公司", "provenance": "unknown"},
                        {"role": "assistant", "body": "收到", "provenance": "assistant"}]
                self.assertIn("问：", memory_tree.extractive_summary(msgs, source="codex"))
                self.assertIn("程序任务/非本人来源", memory_tree.extractive_summary(msgs, source="claude-code"))
                non_cc = llm_transcript.transcript_segments(
                    [(0, "user", "普通非CC用户原话", 1.0, "unknown")], source="codex")
                self.assertNotIn("CC:", non_cc[0])
                cc_prog = llm_transcript.transcript_segments(
                    [(0, "user", "Agent任务指令", 1.0, "programmatic")], source="claude-code")
                self.assertIn("CC:程序/Agent任务指令", cc_prog[0])
            finally:
                db.close()


class FreshSchemaCompatTest(unittest.TestCase):
    def test_secretary_required_fields_exist_and_are_readable_from_fresh_db(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "fresh.db"
            raw = sqlite3.connect(path)
            hub_schema.ensure_schema(raw)
            raw.commit()
            raw.close()
            db = hub_ingest.connect(path)
            try:
                mcols = {r[1] for r in db.execute("pragma table_info(messages)")}
                self.assertTrue({"provenance", "provenance_source", "prompt_source",
                                 "turn_origin", "entrypoint", "transport"} <= mcols)
                ecols = {r[1] for r in db.execute("pragma table_info(event_index)")}
                self.assertTrue({"evidence_provenance", "review_status", "lifecycle"} <= ecols)
                # Secretary-style direct reads against a new empty DB must work.
                self.assertEqual(db.execute(
                    "select role, body, provenance from messages limit 1").fetchall(), [])
                self.assertEqual(db.execute(
                    "select event, evidence_provenance, review_status, lifecycle "
                    "from event_index limit 1").fetchall(), [])
            finally:
                db.close()


class ProtocolCompatTest(unittest.TestCase):
    def test_v2_legacy_five_field_replay_and_metadata_backfill(self):
        td = tempfile.TemporaryDirectory()
        root = Path(td.name)
        path = root / "hub.db"
        _schema_db(path).close()
        legacy_payload = {
            "v": 2, "parent": "",
            "conversations": [["claude-code", "s1", "旧会话", 10.0, 20.0,
                               [["u1", 0, "user", 10.0, "旧消息正文"],
                                ["a1", 1, "assistant", 11.0, "旧回复"]]]],
            "coverage": {"claude-code": [2, 11.0]},
        }
        # Old 5-field unpacking still works everywhere.
        for mid, seq, role, ts, body in legacy_payload["conversations"][0][5]:
            self.assertIsInstance(body, str)
        st1 = hub_ingest.ingest_batch(legacy_payload, "sha-legacy", path=path)
        self.assertEqual(st1["new_rows"], 2)
        # duplicate upload is idempotent replay
        st2 = hub_ingest.ingest_batch(legacy_payload, "sha-legacy", path=path)
        self.assertTrue(st2.get("replay"))
        # legacy CC unknown; non-CC direct user remains old behavior
        db = _schema_db(path)
        pv = db.execute("select provenance from messages where external_id='u1'").fetchone()[0]
        self.assertEqual(pv, provenance.UNKNOWN)
        before = db.execute("select id,seq,body,created_at from messages where external_id='u1'").fetchone()
        chash = db.execute("select content_hash from conversations where id='claude-code:s1'").fetchone()[0]
        cursor_before = db.execute("select count(*) from sync_cursors").fetchone()[0]
        # metadata-only backfill via top-level provenance map, still 5-field messages
        meta_payload = {
            "v": 2, "parent": "", "conversations": [],
            "coverage": {"claude-code": [2, 11.0]},
            "provenance": {"claude-code:s1": {"u1": _meta("sdk", "human", "claude-vscode")}},
        }
        st3 = hub_ingest.ingest_batch(meta_payload, "sha-meta", path=path)
        self.assertEqual(st3["provenance_updated"], 1)
        after = db.execute("select id,seq,provenance,provenance_source,body,created_at from messages where external_id='u1'").fetchone()
        self.assertEqual(after["id"], before["id"])
        self.assertEqual(after["seq"], before["seq"])
        self.assertEqual(after["body"], before["body"])
        self.assertEqual(after["created_at"], before["created_at"])
        self.assertEqual(after["provenance"], provenance.HUMAN_EXPLICIT)
        self.assertEqual(db.execute("select content_hash from conversations where id='claude-code:s1'").fetchone()[0], chash)
        self.assertEqual(db.execute("select count(*) from sync_cursors").fetchone()[0], cursor_before)
        # non-CC legacy user row has direct-human provenance and works as before
        stats = collections.Counter()
        hub_ingest.merge(db, "codex", "c1", "t", 1.0, 2.0,
                         [("x1", 0, "user", 1.0, "非CC用户原文")], "b", stats)
        db.commit()
        self.assertEqual(db.execute("select provenance from messages where external_id='x1'").fetchone()[0],
                         provenance.HUMAN_EXPLICIT)
        db.close()
        td.cleanup()

    def test_snapshot_payload_has_five_field_messages_and_metadata_map(self):
        td = tempfile.TemporaryDirectory()
        root = Path(td.name)
        path = root / "hub.db"
        db = _schema_db(path)
        stats = collections.Counter()
        hub_ingest.merge(db, "claude-code", "snap", "快照", 1.0, 2.0,
                         [("h1", 0, "user", 1.0, "本人输入", _meta("sdk", "human", "claude-vscode")),
                          ("p1", 1, "user", 2.0, "Agent指令", _meta("sdk", "sdk", "sdk-cli")),
                          ("a1", 2, "assistant", 3.0, "AI回复")], "b", stats)
        db.commit(); db.close()
        payload = snapshot_cc.build_payload(path)
        conv = payload["conversations"][0]
        for msg in conv[5]:
            self.assertEqual(len(msg), 5)  # old receivers can unpack strictly 5 fields
            mid, seq, role, ts, body = msg
        self.assertEqual(payload["provenance"]["claude-code:snap"]["h1"]["provenance"], provenance.HUMAN_EXPLICIT)
        self.assertEqual(payload["provenance"]["claude-code:snap"]["p1"]["provenance"], provenance.PROGRAMMATIC)
        # A fresh receiver ingests the snapshot and records provenance.
        dst = _schema_db(root / "dest.db")
        out = hub_ingest.ingest_batch(payload, "snap-sha", path=root / "dest.db")
        self.assertEqual(out["new_rows"], 3)
        got = {r[0]: r[1] for r in dst.execute("select external_id,provenance from messages")}
        self.assertEqual(got["h1"], provenance.HUMAN_EXPLICIT)
        self.assertEqual(got["p1"], provenance.PROGRAMMATIC)
        self.assertEqual(got["a1"], provenance.ASSISTANT)
        self.assertTrue(hub_ingest.ingest_batch(payload, "snap-sha", path=root / "dest.db").get("replay"))
        dst.close(); td.cleanup()


def _windows_sync_script():
    """Locate the private deployment script; never copy it into the public repo."""
    import os
    override = os.environ.get("MEMORY_HUB_WINDOWS_SYNC_SCRIPT", "").strip()
    candidates = [Path(override).expanduser()] if override else []
    candidates.append(Path.home() / ".memory-hub" / "dot_sync.py")
    for path in candidates:
        if path.is_file():
            return path
    return None


class WindowsSyncCompatTest(unittest.TestCase):
    def _load_windows_module(self):
        script = _windows_sync_script()
        if script is None:
            self.skipTest("private Windows sync script not present (set MEMORY_HUB_WINDOWS_SYNC_SCRIPT)")
        fake_hub = types.ModuleType("hub_sync_v2")
        def fp(src, sid, mid, role, text):
            return (hashlib.sha256(json.dumps([src, sid, mid, role, text]).encode()).hexdigest()[:20], "base")
        fake_hub.fp = fp
        fake_hub.machine_envelope = lambda role, text: False
        fake_desktop = types.ModuleType("desktop_mcp")
        old_h = sys.modules.get("hub_sync_v2")
        old_d = sys.modules.get("desktop_mcp")
        old_path = list(sys.path)
        sys.modules["hub_sync_v2"] = fake_hub
        sys.modules["desktop_mcp"] = fake_desktop
        # The private script prepends its own deployment src path at import time;
        # keep the worktree's memory_hub package and restore sys.path afterwards.
        sys.path[:0] = [str(BASE / "src")]
        spec = importlib.util.spec_from_file_location("windows_dot_sync_test", script)
        mod = importlib.util.module_from_spec(spec)
        old_bytecode = sys.dont_write_bytecode
        sys.dont_write_bytecode = True
        try:
            spec.loader.exec_module(mod)
            outside = [
                name for name, m in sys.modules.items()
                if name.startswith("memory_hub") and getattr(m, "__file__", None)
                and not Path(m.__file__).resolve().is_relative_to(BASE)
            ]
            self.assertEqual(outside, [], "private deployment path leaked into imports")
        finally:
            sys.dont_write_bytecode = old_bytecode
            sys.path[:] = old_path
            if old_h is None:
                sys.modules.pop("hub_sync_v2", None)
            else:
                sys.modules["hub_sync_v2"] = old_h
            if old_d is None:
                sys.modules.pop("desktop_mcp", None)
            else:
                sys.modules["desktop_mcp"] = old_d
        return mod

    def test_windows_script_carries_metadata_and_is_5_field_compatible(self):
        td = tempfile.TemporaryDirectory()
        root = Path(td.name)
        projects = root / "projects"; (projects / "proj").mkdir(parents=True)
        recs = [
            {"type": "user", "uuid": "h1", "sessionId": "s1", "timestamp": "2026-12-25T10:00:00Z",
             "promptSource": "sdk", "turnOrigin": "human", "entrypoint": "claude-vscode",
             "message": {"role": "user", "content": "我本人输入"}},
            {"type": "user", "uuid": "p1", "sessionId": "s1", "timestamp": "2026-12-25T10:00:01Z",
             "promptSource": "sdk", "turnOrigin": "sdk", "entrypoint": "sdk-cli",
             "message": {"role": "user", "content": "Agent任务指令"}},
            {"type": "assistant", "uuid": "a1", "sessionId": "s1", "timestamp": "2026-12-25T10:00:02Z",
             "message": {"role": "assistant", "content": "回复"}},
        ]
        path = projects / "proj" / "s1.jsonl"
        path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in recs), encoding="utf-8")
        mod = self._load_windows_module()
        files, partial, sessions = mod.local_rows(projects)
        self.assertEqual((files, partial, len(sessions)), (1, 0, 1))
        st = {"seen": {}, "parent": ""}
        batch, changes = mod.cc_delta(sessions, st)
        self.assertEqual(batch["v"], 2)
        conv = batch["conversations"][0]
        self.assertEqual(len(conv[5]), 3)
        self.assertTrue(all(len(m) == 5 for m in conv[5]))
        self.assertEqual(batch["provenance"]["claude-code:s1"]["h1"]["provenance"], provenance.HUMAN_EXPLICIT)
        self.assertEqual(batch["provenance"]["claude-code:s1"]["p1"]["provenance"], provenance.PROGRAMMATIC)
        # New receiver ingests it; second delta is empty after ack state update.
        db_path = root / "hub.db"
        init = _schema_db(db_path); init.close()
        out = hub_ingest.ingest_batch(batch, "win-batch-1", path=db_path)
        self.assertEqual(out["new_rows"], 3)
        st["seen"].update(changes)
        self.assertEqual(mod.cc_delta(sessions, st)[0]["conversations"], [])
        # Metadata-only change sends no conversation text again: routing travels
        # in the provenance map only and backfills the existing row in place.
        db = _schema_db(db_path)
        before = db.execute("select id,seq,body,created_at from messages where external_id='h1'").fetchone()
        recs[0]["turnOrigin"] = "sdk"; recs[0]["entrypoint"] = "claude-vscode"
        path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in recs), encoding="utf-8")
        _, _, sessions2 = mod.local_rows(projects)
        batch2, changes2 = mod.cc_delta(sessions2, st)
        self.assertEqual(batch2["conversations"], [])
        self.assertEqual(list(batch2["provenance"]["claude-code:s1"]), ["h1"])
        self.assertEqual(batch2["provenance"]["claude-code:s1"]["h1"]["turn_origin"], "sdk")
        self.assertEqual(len(changes2), 1)
        self.assertTrue(next(iter(changes2.values())).startswith("base:"))
        st2 = hub_ingest.ingest_batch(batch2, "win-batch-2", path=db_path)
        self.assertEqual(st2["provenance_updated"], 1)
        after = db.execute("select id,seq,provenance,body,created_at from messages where external_id='h1'").fetchone()
        self.assertEqual((after["id"], after["seq"], after["body"], after["created_at"]),
                         (before["id"], before["seq"], before["body"], before["created_at"]))
        self.assertEqual(after["provenance"], provenance.PROGRAMMATIC)
        db.close(); td.cleanup()


class MigrationTest(unittest.TestCase):
    def test_dry_run_apply_reversible_and_idempotent(self):
        td = tempfile.TemporaryDirectory()
        root = Path(td.name)
        db_path = root / "mig.db"
        db = _schema_db(db_path)
        stats = collections.Counter()
        msgs = [
            ("h1", 0, "user", 10.0, "本人确认入职示例公司"),
            ("p1", 1, "user", 11.0, "Agent计划：把示例项目标记完成"),
            ("s1", 2, "user", 12.0, "系统通知：后台任务完成"),
            ("u1", 3, "user", 13.0, "旧桥接记录来源未知"),
        ]
        hub_ingest.merge(db, "claude-code", "m1", "迁移测试", 10.0, 13.0, msgs, "b1", stats)
        db.commit()
        event_store.ensure_event_schema(db)
        ids = {r["external_id"]: r for r in db.execute("select id,external_id,body,seq from messages")}
        # Simulate old misclassified active user events (fact/decision/plan).
        ev_specs = [("h1", "本人入职示例公司", "fact"), ("p1", "Agent计划被误存为个人计划", "plan"),
                    ("s1", "系统通知被误存为个人事实", "fact"), ("u1", "旧桥接记录被误存", "fact")]
        for idx, (mid, ev, kind) in enumerate(ev_specs):
            db.execute(
                "insert into event_index(conversation_id,event,quote,row_ids,source,kind,confidence,"
                "lifecycle,event_uid,created_at) values(?,?,?,?,?,?,?,?,?,?)",
                ("claude-code:m1", ev, ids[mid]["body"], json.dumps([ids[mid]["id"]]), "user", kind,
                 "high", "active", f"uid-{mid}", 100.0 + idx))
        db.commit()
        orig = {r["id"]: (r["external_id"], r["body"], r["seq"],
                          hashlib.sha256(r["body"].encode()).hexdigest())
                for r in db.execute("select id,external_id,body,seq from messages")}
        orig_events = {r["id"]: (r["lifecycle"], r["event"], r["quote"], r["row_ids"])
                       for r in db.execute("select * from event_index")}
        meta_path = root / "meta.json"
        meta_path.write_text(json.dumps([
            ["h1", "sdk", "human", "claude-vscode"],
            ["p1", "sdk", "sdk", "sdk-cli"],
            ["s1", "system", "task_notification", "claude-vscode"],
        ]), encoding="utf-8")
        # Dry-run does not write anything.
        before_dump = "\n".join(db.iterdump())
        dry = migrate.run_migration(db_path, str(meta_path), apply=False)
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["messages"]["classified"].get(provenance.HUMAN_EXPLICIT), 1)
        self.assertEqual(dry["messages"]["classified"].get(provenance.PROGRAMMATIC), 1)
        self.assertEqual(dry["messages"]["classified"].get(provenance.SYSTEM), 1)
        # Reopen read-only dump compare after closing connection to avoid WAL noise.
        self.db = db
        res = migrate.run_migration(db_path, str(meta_path), apply=True)
        self.assertEqual(res["messages"]["classified"].get(provenance.UNKNOWN), 1)
        self.assertEqual(res["events"]["applied"].get("confirmed_human"), 1)
        self.assertEqual(res["events"]["applied"].get("quarantined"), 2)
        self.assertEqual(res["events"]["applied"].get("pending_review"), 1)
        self.assertEqual(res["integrity"]["body_mismatches"], 0)
        # Original ids/text/seq/hashes unchanged; event ids and text preserved.
        for row in db.execute("select id,external_id,body,seq from messages"):
            self.assertEqual(orig[row["id"]], (row["external_id"], row["body"], row["seq"],
                                               hashlib.sha256(row["body"].encode()).hexdigest()))
        for row in db.execute("select id,lifecycle,event,quote,row_ids from event_index"):
            ore = orig_events[row["id"]]
            self.assertEqual((row["event"], row["quote"], row["row_ids"]), ore[1:])
        states = {r["event_uid"]: (r["lifecycle"], r["review_status"], r["evidence_provenance"])
                  for r in db.execute("select * from event_index")}
        self.assertEqual(states["uid-h1"], ("active", "confirmed_human", provenance.HUMAN_EXPLICIT))
        self.assertEqual(states["uid-p1"], ("quarantined", "quarantined", provenance.PROGRAMMATIC))
        self.assertEqual(states["uid-s1"], ("quarantined", "quarantined", provenance.SYSTEM))
        self.assertEqual(states["uid-u1"], ("pending_review", "pending_review", provenance.UNKNOWN))
        # Personal event search hides quarantined/pending; human remains.
        res_search = event_search.search_events(db, {"query": "示例", "limit": 20})
        self.assertEqual([h["provenance"] for h in res_search["hits"]], [provenance.HUMAN_EXPLICIT])
        # Idempotent second apply changes no metadata/events.
        res2 = migrate.run_migration(db_path, str(meta_path), apply=True)
        self.assertEqual(res2["messages"]["updated_metadata"], 0)
        self.assertEqual(sum(res2["events"]["applied"].values()), 0)
        # Rollback restores previous provenance/lifecycle and keeps raw text/ids.
        rb = migrate.run_rollback(db_path)
        self.assertEqual(rb["rolled_back_events"], 4)
        self.assertGreaterEqual(rb["rolled_back_messages"], 4)
        self.assertEqual(db.execute("select count(*) from event_index where lifecycle='active'").fetchone()[0], 4)
        self.assertTrue(all(r["provenance"] == provenance.UNKNOWN
                            for r in db.execute("select provenance from messages")))
        db.close(); td.cleanup()

    def test_rollback_skips_normal_sync_and_keeps_pre_migration_baseline(self):
        td = tempfile.TemporaryDirectory()
        root = Path(td.name)
        db_path = root / "mig2.db"
        db = _schema_db(db_path)
        try:
            stats = collections.Counter()
            hub_ingest.merge(db, "claude-code", "r1", "回滚边界", 1.0, 2.0,
                             [("u1", 0, "user", 10.0, "旧记录正文")], "b0", stats)
            db.commit()
            human_meta = {"prompt_source": "sdk", "turn_origin": "human", "entrypoint": "claude-vscode"}
            meta_payload = {
                "v": 2, "parent": "", "conversations": [],
                "coverage": {"claude-code": [1, 10.0]},
                "provenance": {"claude-code:r1": {"u1": human_meta}},
            }
            st = hub_ingest.ingest_batch(meta_payload, "normal-meta", path=db_path)
            self.assertEqual(st["provenance_updated"], 1)
            rb0 = migrate.run_rollback(db_path)
            self.assertEqual(rb0["rolled_back_messages"], 0)
            self.assertEqual(db.execute(
                "select provenance from messages where external_id='u1'").fetchone()[0],
                provenance.HUMAN_EXPLICIT)
            # A later migration records the pre-migration state as its baseline.
            meta_path = root / "meta.json"
            meta_path.write_text(json.dumps([["u1", "sdk", "sdk", "sdk-cli"]]), encoding="utf-8")
            migrate.run_migration(db_path, str(meta_path), apply=True)
            self.assertEqual(db.execute(
                "select provenance from messages where external_id='u1'").fetchone()[0],
                provenance.PROGRAMMATIC)
            rb = migrate.run_rollback(db_path)
            self.assertEqual(rb["rolled_back_messages"], 1)
            row = db.execute(
                "select provenance,provenance_source,body from messages where external_id='u1'").fetchone()
            self.assertEqual(row["provenance"], provenance.HUMAN_EXPLICIT)
            self.assertEqual(row["body"], "旧记录正文")
        finally:
            db.close()
            td.cleanup()


if __name__ == "__main__":
    unittest.main()
