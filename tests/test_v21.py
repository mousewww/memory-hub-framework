"""V2.1 regression tests: event attribution checks, relevance ranking, time filtering, L2 chunking."""
import json
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest import mock
from contextlib import closing
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE / "src"))

from memory_hub.events import event_build  # noqa: E402
from memory_hub.llm import hub_llm  # noqa: E402
from memory_hub.core import hub_facade as memory_hub  # noqa: E402
from memory_hub.core.hub_ingest import connect  # noqa: E402


def make_db(td):
    p = Path(td) / "t.db"
    db = memory_hub.open_db(p)
    db.close()
    return p


def add_conv(db, cid, title, msgs):
    db.execute("insert into conversations(id,source,external_id,title,created_at,updated_at,msg_count,char_count,content_hash) values(?,?,?,?,?,?,?,?,?)",
               (cid, cid.split(":")[0], cid, title, 1700000000.0, 1700000000.0, len(msgs), 0, "h"))
    for i, (role, body, ts) in enumerate(msgs):
        db.execute("insert into messages(conversation_id,external_id,seq,role,created_at,body) values(?,?,?,?,?,?)",
                   (cid, f"m{i}", i, role, ts, body))
    return db.execute("select id, seq, role, body from messages where conversation_id=? order by seq", (cid,)).fetchall()


def add_event(db, cid, event, entities, status, source, quote, row_ids, created_at, event_time=None, event_ts=None, stated_at=None, kind="fact"):
    db.execute(
        "insert into event_index(conversation_id,event_time,event,entities,status,source,quote,row_ids,confidence,model,created_at,kind,stated_at,event_ts)"
        " values(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (cid, event_time or "", event, json.dumps(entities, ensure_ascii=False), status, source, quote,
         json.dumps(row_ids), "high", "test", created_at, kind, stated_at, event_ts),
    )


class StoreValidationTest(unittest.TestCase):
    def test_source_and_quote_are_verified(self):
        with tempfile.TemporaryDirectory() as td, closing(connect(make_db(td))) as db:
            rows = add_conv(db, "chatgpt:c1", "t", [
                ("user", "我上周去面试了，新能源面试挂了", 1765280000.0),
                ("assistant", "AI分析：你可以考虑别的方向", 1765280060.0),
                ("user", "明天还有一场面试", 1765280120.0),
            ])
            u0 = rows[0][0]
            a1 = rows[1][0]
            # valid user event with exact quote
            n, dropped = event_build.store(db, "chatgpt:c1", [{
                "event": "新能源面试未通过", "kind": "result", "quote": "新能源面试挂了",
                "seq_range": [0, 0], "time": "", "entities": ["新能源"], "status": "未通过", "confidence": "high"}], "m")
            self.assertEqual((n, dropped), (1, 0))
            # hallucinated quote == must be dropped
            n, dropped = event_build.store(db, "chatgpt:c1", [{
                "event": "用户拿到offer", "kind": "result", "quote": "我拿到offer了",
                "seq_range": [0, 0], "time": "", "confidence": "high"}], "m")
            self.assertEqual(n, 0)
            # assistant quote must not become user fact
            n, dropped = event_build.store(db, "chatgpt:c1", [{
                "event": "用户去新能源面试", "kind": "fact", "quote": "AI分析：你可以考虑别的方向",
                "seq_range": [0, 1], "time": "", "confidence": "high"}], "m")
            self.assertEqual(n, 0)
            # wide seq_range containing assistant is narrowed to the user message
            n, dropped = event_build.store(db, "chatgpt:c1", [{
                "event": "新能源面试未通过", "kind": "result", "quote": "新能源面试挂了",
                "seq_range": [0, 1], "time": "", "confidence": "high"}], "m")
            self.assertEqual((n, dropped), (1, 0))
            # ungrounded time is cleared+low; grounded time preserved
            n, dropped = event_build.store(db, "chatgpt:c1", [{
                "event": "明天还有面试", "kind": "plan", "quote": "明天还有一场面试",
                "seq_range": [2, 2], "time": "2023-01-02 10:00", "confidence": "medium"}], "m")
            self.assertEqual(n, 1)
            r = db.execute("select event_time, event_ts, stated_at, confidence, row_ids from event_index order by id desc limit 1").fetchone()
            self.assertEqual(r["event_time"], "")
            self.assertIsNone(r["event_ts"])
            self.assertEqual(r["confidence"], "low")
            self.assertEqual(json.loads(r["row_ids"]), [rows[2][0]])
            # all kept rows: source user, role user
            bad = db.execute("select count(*) from event_index where source!='user'").fetchone()[0]
            self.assertEqual(bad, 0)


class SearchRankingTest(unittest.TestCase):
    def test_relevance_beats_recency_and_date_filter_uses_event_ts(self):
        with tempfile.TemporaryDirectory() as td, closing(connect(make_db(td))) as db:
            rows = add_conv(db, "chatgpt:c1", "新能源", [("user", "新能源面试挂了 12月9日", 1765280000.0)])
            add_conv(db, "chatgpt:c2", "别的事", [("user", "今天吃饭", 1765280100.0)])
            now = time.time()
            import datetime as dt
            from memory_hub.core.hub_core import LOCAL_TZ
            ts_1209 = dt.datetime(2025, 12, 9, 12, 0, tzinfo=LOCAL_TZ).timestamp()
            stated = 1765280000.0
            # old relevant event, indexed long ago
            add_event(db, "chatgpt:c1", "新能源公司的面试未通过", ["新能源公司", "面试"], "未通过", "user",
                      "新能源面试挂了", [rows[0][0]], now - 5000, event_time="2025-12-09", event_ts=ts_1209,
                      stated_at=stated, kind="result")
            # recent irrelevant events that contain only one weak term or nothing
            ts_1210 = dt.datetime(2025, 12, 10, 12, 0, tzinfo=LOCAL_TZ).timestamp()
            for i in range(5):
                add_event(db, "chatgpt:c2", f"无关的近期事件 面试 {i}", ["无关"], "", "user",
                          "", [rows[0][0]], now + i, event_time="2025-12-10", event_ts=ts_1210, stated_at=stated)
            res = event_build.search_events(db, {"query": "新能源 面试", "limit": 3})
            self.assertEqual(res["hits"][0]["event"], "新能源公司的面试未通过")
            # entity-first ranking
            res = event_build.search_events(db, {"query": "面试", "entity": "新能源公司", "limit": 3})
            self.assertEqual(res["hits"][0]["event"], "新能源公司的面试未通过")
            # date filter: includes event whose occurrence ts is in range, excludes unknown ones
            add_event(db, "chatgpt:c1", "时间未知的新能源事件", ["新能源"], "", "user", "新能源面试挂了",
                      [rows[0][0]], now, event_time="", event_ts=None, stated_at=stated)
            res = event_build.search_events(db, {"query": "新能源 面试", "from_date": "2025-12-09", "to_date": "2025-12-09", "limit": 5})
            self.assertEqual(len(res["hits"]), 1)
            self.assertEqual(res["hits"][0]["event"], "新能源公司的面试未通过")
            self.assertGreaterEqual(res["unknown_time_excluded"], 1)


class L2ChunkTest(unittest.TestCase):
    def test_segments_cover_everything(self):
        msgs = [(i, "user" if i % 2 == 0 else "assistant", (f"第{i}条内容" + "填充" * 50), 1700000000.0 + i) for i in range(80)]
        segs = hub_llm.transcript_segments(msgs, limit=1500)
        self.assertGreater(len(segs), 1)
        joined = "\n".join(segs)
        for i in range(80):
            self.assertIn(f"第{i}条内容", joined)
            self.assertIn(f"[#{i} ", joined)
        # a single oversized message is split without loss
        big = "开始" + "甲" * 5000 + "结尾"
        segs = hub_llm.transcript_segments([(1, "user", big, 1700000000.0)], limit=1000)
        joined = "".join(segs).replace("\n", "")
        self.assertIn("开始", joined)
        self.assertIn("结尾", joined)
        self.assertEqual(joined.count("甲"), 5000)

    def test_quote_verification(self):
        msgs = [(0, "user", "我面试挂了", 1700000000.0)]
        norm = [(0, "user", hub_llm._norm_quote("我面试挂了"))]
        ok, bad = hub_llm._verify_quotes([{"seq": 0, "role": "user", "quote": "我面试挂了"}], norm)
        self.assertEqual((len(ok), bad), (1, 0))
        ok, bad = hub_llm._verify_quotes([{"seq": 0, "role": "user", "quote": "我拿到offer了"}], norm)
        self.assertEqual((len(ok), bad), (0, 1))


class ModelFallbackTest(unittest.TestCase):
    def test_free_quota_falls_back_and_cools_down(self):
        calls = []

        class P:
            def __init__(self, rc, out="", err=""):
                self.returncode, self.stdout, self.stderr = rc, out, err

        def fake_run(cmd, **kw):
            model = cmd[cmd.index("-m") + 1]
            calls.append(model)
            if model.startswith("provider-a/"):
                return P(1, "", "Error: Free usage limit reached.")
            return P(0, '{"ok":true}', "")

        from memory_hub import hub_config

        orig = hub_llm._free_down_until
        orig_prefix = hub_config.FREE_TIER_PREFIX
        hub_llm._free_down_until = 0.0
        hub_config.FREE_TIER_PREFIX = "provider-a/"
        try:
            with mock.patch.object(hub_llm.subprocess, "run", side_effect=fake_run), \
                 mock.patch.object(hub_llm.time, "sleep", lambda *_: None):
                hub_llm.reset_models_used()
                out = hub_llm.run_opencode(
                    "provider-a/free#high", "p", timeout=5,
                    fallbacks=["provider-b/paid#high"])
                self.assertEqual(out.strip(), '{"ok":true}')
                self.assertEqual(hub_llm.models_used(), ["provider-b/paid#high"])
                self.assertEqual(calls, [
                    "provider-a/free#high",
                    "provider-b/paid#high"])
                calls.clear()
                hub_llm.reset_models_used()
                hub_llm.run_opencode(
                    "provider-a/free#high", "p", timeout=5,
                    fallbacks=["provider-b/paid#high"])
                self.assertEqual(calls, ["provider-b/paid#high"])
        finally:
            hub_llm._free_down_until = orig
            hub_config.FREE_TIER_PREFIX = orig_prefix


class JsonRetryTest(unittest.TestCase):
    def test_prose_output_retried_with_reminder(self):
        calls = []

        def fake_call(llm, system, prompt, **kw):
            calls.append(prompt)
            if len(calls) == 1:
                return "我觉得这段对话主要是在聊桌面任务。"
            return '{"notes": [{"text": "x"}]}'

        with mock.patch.object(hub_llm, "call_llm", side_effect=fake_call), \
             mock.patch.object(hub_llm.time, "sleep", lambda *_: None):
            obj = hub_llm._call_json_retry({}, "sys", "orig prompt")
        self.assertEqual(obj["notes"][0]["text"], "x")
        self.assertEqual(len(calls), 2)
        self.assertNotIn("再次强调", calls[0])
        self.assertIn("再次强调", calls[1])

    def test_context_limit_raises_immediately(self):
        calls = []

        def fake_call(llm, system, prompt, **kw):
            calls.append(prompt)
            return "<system>ERROR: context is too long (long_context_pricing_limit)</system>"

        with mock.patch.object(hub_llm, "call_llm", side_effect=fake_call), \
             mock.patch.object(hub_llm.time, "sleep", lambda *_: None):
            with self.assertRaises(hub_llm.ContextLimitError):
                hub_llm._call_json_retry({}, "sys", "orig")
        self.assertEqual(len(calls), 1)

    def test_timeout_raises_immediately(self):
        calls = []

        def fake_call(llm, system, prompt, **kw):
            calls.append(prompt)
            raise hub_llm.ModelTimeoutError("opencode timeout")

        with mock.patch.object(hub_llm, "call_llm", side_effect=fake_call):
            with self.assertRaises(hub_llm.ModelTimeoutError):
                hub_llm._call_json_retry({}, "sys", "orig")
        self.assertEqual(len(calls), 1)

    def test_segment_notes_splits_on_timeout_and_keeps_both_halves(self):
        calls = []

        def fake_retry(llm, system, prompt, **kw):
            calls.append(prompt)
            if len(calls) == 1:
                raise hub_llm.ModelTimeoutError("opencode timeout")
            # return one note naming which half was seen
            marker = "前半" if "前半" in prompt else "后半"
            return {"notes": [{"kind": "fact", "speaker": "user", "text": marker, "quote": marker}]}

        seg = ("前半" + "甲" * 3000 + "\n" + "后半" + "乙" * 3000)
        with mock.patch.object(hub_llm, "_call_json_retry", side_effect=fake_retry):
            notes = hub_llm._segment_notes({}, "head\n", seg, 1, 1)
        self.assertEqual([n["text"] for n in notes], ["前半", "后半"])
        self.assertEqual(len(calls), 3)
        joined = calls[1] + calls[2]
        self.assertEqual(joined.count("甲"), 3000)
        self.assertEqual(joined.count("乙"), 3000)

    def test_segment_checkpoint_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            con = hub_llm._ckpt_open(Path(td) / "c.db")
            hub_llm._ckpt_save(con, "cid1", 2, 5, "h2", [{"text": "note2"}], "m")
            self.assertEqual(hub_llm._ckpt_load(con, "cid1", 2, 5, "h2"), [{"text": "note2"}])
            self.assertIsNone(hub_llm._ckpt_load(con, "cid1", 2, 5, "otherhash"))
            self.assertIsNone(hub_llm._ckpt_load(con, "cid1", 3, 5, "h2"))
            hub_llm._ckpt_clear(con, "cid1")
            self.assertIsNone(hub_llm._ckpt_load(con, "cid1", 2, 5, "h2"))
            con.close()


class SegmentCheckpointTest(unittest.TestCase):
    def _conv(self):
        return {"id": "chatgpt:cp1", "source": "chatgpt", "title": "t",
                "updated_at": 1700000000.0, "content_hash": "h"}

    def test_interrupted_segmented_run_resumes_without_redoing_segments(self):
        msgs = [(0, "user", "开始", 1700000000.0), (1, "assistant", "收到", 1700000001.0)]
        calls = []
        seen = []

        def fake_retry(llm, system, prompt, **kw):
            if system == hub_llm.L2_SEG_SYSTEM:
                for tag in ("SEGONE", "SEGTWO", "SEGTHREE"):
                    if tag in prompt:
                        calls.append(tag)
                        if tag not in seen:
                            seen.append(tag)
                            if tag == "SEGTWO":
                                raise hub_llm.ModelTimeoutError("timeout")
                        return {"notes": [{"kind": "fact", "speaker": "user", "text": tag, "quote": tag}]}
            if system == hub_llm.L2_MERGE_SYSTEM:
                return {"title": "t", "summary": "merged", "decisions": "", "ai_analysis": "",
                        "entities": [], "tags": [], "quotes": []}
            raise AssertionError("unexpected system")

        with tempfile.TemporaryDirectory() as td:
            dbp = Path(td) / "d.db"
            with mock.patch.object(hub_llm, "transcript_segments", return_value=["SEGONE", "SEGTWO", "SEGTHREE"]), \
                 mock.patch.object(hub_llm, "_call_json_retry", side_effect=fake_retry):
                with self.assertRaises(hub_llm.ModelTimeoutError):
                    hub_llm._distill_one(self._conv(), msgs, {"model": "m"}, db_path=dbp)
                con = hub_llm._ckpt_open(dbp)
                left = [r[0] for r in con.execute("select seg_idx from l2_segment_checkpoints order by seg_idx")]
                self.assertEqual(left, [1])
                con.close()
                calls.clear()
                out, invalid, nseg = hub_llm._distill_one(self._conv(), msgs, {"model": "m"}, db_path=dbp)
                self.assertEqual(out["summary"], "merged")
                self.assertEqual(nseg, 3)
                # SEGONE came from the checkpoint, SEGTWO/SEGTHREE were called fresh
                self.assertEqual(calls, ["SEGTWO", "SEGTHREE"])
                con = hub_llm._ckpt_open(dbp)
                self.assertEqual(con.execute("select count(*) from l2_segment_checkpoints").fetchone()[0], 0)
                con.close()

    def test_single_call_failure_splits_into_segments(self):
        msgs = [(0, "user", "甲" * 200 + "\n" + "乙" * 200, 1700000000.0)]
        systems = []

        def fake_retry(llm, system, prompt, **kw):
            systems.append(system)
            if system == hub_llm.L2_FULL_SYSTEM:
                raise hub_llm.ContextLimitError("too long")
            if system == hub_llm.L2_SEG_SYSTEM:
                tag = "LEFT" if "甲" in prompt else "RIGHT"
                return {"notes": [{"kind": "fact", "speaker": "user", "text": tag, "quote": tag}]}
            if system == hub_llm.L2_MERGE_SYSTEM:
                return {"title": "t", "summary": "ok", "decisions": "", "ai_analysis": "",
                        "entities": [], "tags": [], "quotes": []}
            raise AssertionError(system)

        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(hub_llm, "_call_json_retry", side_effect=fake_retry):
            out, invalid, nseg = hub_llm._distill_one(self._conv(), msgs, {"model": "m"}, db_path=Path(td) / "d.db")
        self.assertEqual(out["summary"], "ok")
        self.assertEqual(nseg, 2)
        self.assertEqual(systems.count(hub_llm.L2_SEG_SYSTEM), 2)
        self.assertNotIn(hub_llm.ModelTimeoutError, systems)


class CjkPartialMatchTest(unittest.TestCase):
    def test_partial_cjk_term_breaks_near_tie_without_full_hit(self):
        with tempfile.TemporaryDirectory() as td, closing(connect(make_db(td))) as db:
            rows = add_conv(db, "chatgpt:c1", "t", [("user", "看到示例科技主要招实施，计划第一轮用邮件", 1765280000.0)])
            now = time.time()
            add_event(db, "chatgpt:c1", "看到示例科技主要招实施", ["示例科技", "招聘平台"], "计划中", "user",
                      "看到示例科技主要招实施", [rows[0][0]], now - 10, event_time="2025-12-09", stated_at=now - 20, kind="plan")
            add_event(db, "chatgpt:c1", "公司为示例科技，主营示例软件", ["示例科技", "示例ERP"], "已明确", "user",
                      "公司为示例科技，主营示例软件", [rows[0][0]], now, event_time="2025-12-10", stated_at=now - 10, kind="fact")
            res = event_build.search_events(db, {"query": "示例科技 招聘", "limit": 5})
            self.assertIn("招实施", res["hits"][0]["event"])


class CompanyQueryTest(unittest.TestCase):
    def test_query_terms_splits_possessive_de(self):
        from memory_hub.core.hub_recall import query_terms
        terms = query_terms("我目前公司的产品")
        self.assertIn("公司", terms)
        self.assertIn("产品", terms)
        self.assertNotIn("公司的产品", terms)
        self.assertEqual(set(event_build._keywords(query_terms("我目前公司的产品", synonyms=False))), {"公司", "产品"})
        t2 = query_terms("目前公司的产品有哪些")
        kw2 = set(event_build._keywords(query_terms("目前公司的产品有哪些", synonyms=False)))
        self.assertEqual(kw2, {"公司", "产品"})
        self.assertIn("产品", t2)

    def test_current_company_state_expands_query_but_not_former_company(self):
        with tempfile.TemporaryDirectory() as td, closing(connect(make_db(td))) as db:
            rows = add_conv(db, "chatgpt:now", "t", [("user", "公司是示例科技，卖示例ERP的软件", 1765280000.0)])
            add_conv(db, "chatgpt:other", "t", [("user", "那个公司的产品是别的", 1765280000.0)])
            now = time.time()
            add_event(db, "chatgpt:now", "公司产品分三大体系：AI套件、ERP、小微组件", ["示例科技", "AI套件", "ERP"], "已明确", "user",
                      "公司是示例科技，卖示例ERP的软件", [rows[0][0]], now, event_time="2025-12-09", stated_at=now - 40, kind="fact")
            add_event(db, "chatgpt:other", "那个公司的产品介绍", ["别的"], "", "user",
                      "那个公司的产品是别的", [rows[0][0]], now + 1, event_time="2025-12-09", stated_at=now - 30, kind="fact")
            db.execute(
                "insert into memory_states(domain,key,value,stability,confidence,stated_at,effective_from,valid_to,"
                "source,source_conv_id,source_row_id,quote,note,created_at,updated_at) values"
                "('career','company','示例科技（示例软件代理商）；产品线：示例ERP ERP、云星空、精斗云','evolving','high',?,?,NULL,"
                "'mcp','chatgpt:now',NULL,'','',?,?)",
                (now - 100, now - 100, now, now),
            )
            res = event_build.search_events(db, {"query": "我目前公司的产品", "limit": 5})
            self.assertTrue(res["hits"])
            self.assertIn("三大体系", res["hits"][0]["event"])
            # a former/that company query must not be expanded with the current employer
            res2 = event_build.search_events(db, {"query": "那个公司 产品", "limit": 5})
            self.assertEqual(res2["hits"][0]["event"], "那个公司的产品介绍")


class L0VersionTest(unittest.TestCase):
    def test_new_versions_and_history(self):
        with tempfile.TemporaryDirectory() as td, closing(connect(make_db(td))) as db:
            # legacy row without history gets a baseline version
            db.execute("insert into l0_profile(key,category,content,updated_at,source) values('legacy_x','profile','old content',1700000000,'manual')")
            from memory_hub.core.hub_core import ensure_l0_history, save_l0_profile
            ensure_l0_history(db)
            h = db.execute("select version,change_type from l0_profile_history where key='legacy_x'").fetchall()
            self.assertEqual([tuple(x) for x in h], [(1, "baseline")])
            r1 = save_l0_profile(db, "core_profile", "v1 content", change_reason="初始画像", change_type="baseline")
            self.assertTrue(r1["changed"])
            self.assertEqual(r1["version"], 1)
            # identical rewrite is a no-op
            r_same = save_l0_profile(db, "core_profile", "v1 content", change_reason="重复")
            self.assertFalse(r_same["changed"])
            self.assertEqual(r_same["version"], 1)
            r2 = save_l0_profile(db, "core_profile", "v2 content", change_reason="新入职：测试公司", change_type="onboarding", evidence="row=1")
            self.assertEqual(r2["version"], 2)
            rows = db.execute("select version,content,change_reason,change_type,evidence from l0_profile_history where key='core_profile' order by version").fetchall()
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["content"], "v1 content")
            self.assertEqual(rows[1]["content"], "v2 content")
            self.assertEqual(rows[1]["change_reason"], "新入职：测试公司")
            self.assertEqual(rows[1]["evidence"], "row=1")
            self.assertEqual(db.execute("select content from l0_profile where key='core_profile'").fetchone()[0], "v2 content")


class NoiseFilterTest(unittest.TestCase):
    def test_classifier(self):
        from memory_hub.core import hub_noise
        self.assertEqual(hub_noise.classify_noise("user", "<cb_summary> text")[0], 1)
        self.assertEqual(hub_noise.classify_noise("user", "<environment_context> x")[0], 1)
        self.assertEqual(hub_noise.classify_noise("user", "The following is the Codex agent history")[0], 1)
        self.assertEqual(hub_noise.classify_noise("user", "正常用户提问：公司产品有哪些")[0], 0)
        self.assertEqual(hub_noise.classify_noise("assistant", "正常回答，解释 MCP 的 command 字段")[0], 0)
        self.assertEqual(hub_noise.classify_noise("user", "Repeated tool call detected: x")[0], 1)

    def test_l3_search_hides_noise_by_default(self):
        from memory_hub.core import hub_noise
        from memory_hub.core import fast_read
        with tempfile.TemporaryDirectory() as td, closing(connect(make_db(td))) as db:
            add_conv(db, "chatgpt:n1", "t", [
                ("user", "uniqnorm 正常用户消息", 1765280000.0),
                ("user", "<cb_summary> uniqhide 机器摘要", 1765280010.0),
            ])
            hub_noise.backfill(db)
            txt = fast_read.search_exact(db, {"query": "uniqnorm"})
            self.assertIn("uniqnorm", txt)
            txt2 = fast_read.search_exact(db, {"query": "uniqhide"})
            self.assertNotIn("uniqhide", txt2)
            txt3 = fast_read.search_exact(db, {"query": "uniqhide", "include_noise": True})
            self.assertIn("uniqhide", txt3)
            dd = fast_read.drilldown_conversation(db, "chatgpt:n1")
            self.assertNotIn("uniqhide", dd)
            dd2 = fast_read.drilldown_conversation(db, "chatgpt:n1", include_noise=True)
            self.assertIn("uniqhide", dd2)


class StateMaintenanceTest(unittest.TestCase):
    def test_onboarding_resignation_move_and_l0_versions(self):
        from memory_hub.pipeline import state_maint
        with tempfile.TemporaryDirectory() as td, closing(connect(make_db(td))) as db:
            now = time.time()
            rows = add_conv(db, "chatgpt:job", "t", [("user", "刚入职示例科技，做示例岗位", now - 100)])
            add_event(db, "chatgpt:job", "刚入职示例科技，做示例岗位", ["示例科技", "软件销售"], "", "user",
                      "刚入职示例科技，做示例岗位", [rows[0][0]], now, event_time="2025-01-05", stated_at=now - 100, kind="fact")
            r1 = state_maint.maintain(db, scan_all=True)
            self.assertEqual([c["type"] for c in r1["state_changes"]], ["onboarding"])
            db.execute("update event_index set id=id+100")
            comp = db.execute("select value from memory_states where domain='career' and key='company' and valid_to is null").fetchone()
            self.assertIn("示例科技", comp[0])
            role = db.execute("select value from memory_states where domain='career' and key='role' and valid_to is null").fetchone()
            self.assertIn("已入职示例科技", role[0])
            v1 = db.execute("select version,change_reason from l0_profile_history where key='current_status' order by version desc limit 1").fetchone()
            self.assertEqual(v1["version"], 1)
            self.assertIn("新入职", v1["change_reason"])

            rows2 = add_conv(db, "chatgpt:leave", "t", [("user", "我从示例科技离职了", now - 50)])
            db.execute("insert into event_index(conversation_id,event,entities,status,source,quote,row_ids,confidence,model,created_at,kind,stated_at,event_ts) values(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       ("chatgpt:leave", "从示例科技离职", json.dumps(["示例科技"], ensure_ascii=False), "", "user", "我从示例科技离职了",
                        json.dumps([rows2[0][0]]), "high", "t", now, "fact", now - 50, now - 50))
            r2 = state_maint.maintain(db)
            self.assertEqual([c["type"] for c in r2["state_changes"]], ["resignation"])
            self.assertIsNone(db.execute("select valid_to from memory_states where domain='career' and key='company' and valid_to is null").fetchone())
            role2 = db.execute("select value from memory_states where domain='career' and key='role' and valid_to is null").fetchone()
            self.assertIn("已离职", role2[0])
            v2 = db.execute("select version,change_reason from l0_profile_history where key='current_status' order by version desc limit 1").fetchone()
            self.assertEqual(v2["version"], 2)
            self.assertIn("离职", v2["change_reason"])
            # old version is still readable
            old = db.execute("select content from l0_profile_history where key='current_status' and version=1").fetchone()
            self.assertIn("已入职示例科技", old[0])

            rows3 = add_conv(db, "chatgpt:move", "t", [("user", "今天搬入万科公寓", now - 20)])
            db.execute("insert into event_index(conversation_id,event,entities,status,source,quote,row_ids,confidence,model,created_at,kind,stated_at,event_ts) values(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       ("chatgpt:move", "搬入万科公寓", json.dumps(["万科公寓"], ensure_ascii=False), "", "user", "今天搬入万科公寓",
                        json.dumps([rows3[0][0]]), "high", "t", now, "fact", now - 20, now - 20))
            r3 = state_maint.maintain(db)
            self.assertEqual([c["type"] for c in r3["state_changes"]], ["move"])
            v3 = db.execute("select version,change_reason from l0_profile_history where key='current_status' order by version desc limit 1").fetchone()
            self.assertEqual(v3["version"], 3)
            self.assertIn("搬家/入住", v3["change_reason"])
            home = db.execute("select value from memory_states where domain='life' and key='residence' and valid_to is null").fetchone()
            self.assertIn("万科公寓", home[0])


class FeedbackTest(unittest.TestCase):
    def test_feedback_boosts_good_and_suppresses_bad(self):
        from memory_hub.core import hub_feedback
        with tempfile.TemporaryDirectory() as td, closing(connect(make_db(td))) as db:
            rows = add_conv(db, "chatgpt:f1", "t", [("user", "测试反馈查询 内容", 1765280000.0)])
            now = time.time()
            add_event(db, "chatgpt:f1", "正确的事件甲", ["甲"], "", "user", "测试反馈查询 内容", [rows[0][0]], now - 10, stated_at=now - 20, kind="fact")
            add_event(db, "chatgpt:f1", "错误的事件乙", ["乙"], "", "user", "测试反馈查询 内容", [rows[0][0]], now, stated_at=now - 10, kind="fact")
            id_a = db.execute("select id from event_index where event='正确的事件甲'").fetchone()[0]
            id_b = db.execute("select id from event_index where event='错误的事件乙'").fetchone()[0]
            hub_feedback.record(db, "测试反馈查询", "bad", event_ids=[id_b], note="不是要的")
            hub_feedback.record(db, "测试反馈查询", "good", event_ids=[id_a], corrected_fact="正确的是甲")
            res = event_build.search_events(db, {"query": "测试反馈查询", "limit": 5})
            self.assertEqual(res["hits"][0]["id"], id_a)
            self.assertNotIn(id_b, [h["id"] for h in res["hits"]])
            self.assertTrue(res["feedback_applied"])
            self.assertEqual(res["confirmed_answers"], ["正确的是甲"])
            # a similar phrasing shares feedback via term overlap (partial weight)
            res2 = event_build.search_events(db, {"query": "测试反馈查询 有哪些", "limit": 5})
            self.assertIn(id_a, [h["id"] for h in res2["hits"]])
            # an unrelated query is unaffected and does not apply the rules
            res3 = event_build.search_events(db, {"query": "完全无关 其他", "limit": 5})
            self.assertFalse(res3["feedback_applied"])

    def test_feedback_tool_and_recall_confirmed_answer(self):
        from memory_hub.server.mcp_server import handle_tool
        with tempfile.TemporaryDirectory() as td:
            p = make_db(td)
            db = connect(p)
            add_conv(db, "chatgpt:f2", "t", [("user", "红枣查询 内容", 1765280000.0)])
            db.commit()
            db.close()
            r = handle_tool(Path(p), "memory_feedback", {
                "query": "红枣查询", "verdict": "good", "conversation_ids": ["chatgpt:f2"],
                "corrected_fact": "红枣答案是X",
            })
            self.assertIn('"saved": 1', r["content"][0]["text"])
            r2 = handle_tool(Path(p), "memory_recall", {"query": "红枣查询", "max_chars": 600})
            txt = r2["content"][0]["text"]
            self.assertIn("已确认答案", txt)
            self.assertIn("红枣答案是X", txt)


class L2NoiseTest(unittest.TestCase):
    def test_noise_message_excluded_from_transcript(self):
        conv = {"id": "chatgpt:noise1", "source": "chatgpt", "title": "t",
                "updated_at": 1700000000.0, "content_hash": "h"}
        msgs = [
            (0, "user", "正常用户问题AAA", 1700000000.0, 0),
            (1, "assistant", "<cb_summary> noiseBBB machine summary", 1700000001.0, 1),
            (2, "assistant", "正常回答CCC", 1700000002.0, 0),
        ]
        captured = {}

        def fake_retry(llm, system, prompt, **kw):
            captured["prompt"] = prompt
            return {"title": "t", "summary": "s", "decisions": "", "ai_analysis": "",
                    "entities": [], "tags": [], "quotes": [{"seq": 0, "role": "user", "quote": "正常用户问题AAA"}]}

        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(hub_llm, "_call_json_retry", side_effect=fake_retry):
            out, invalid, n = hub_llm._distill_one(conv, msgs, {"model": "m"}, db_path=Path(td) / "d.db")
        self.assertIn("正常用户问题AAA", captured["prompt"])
        self.assertIn("正常回答CCC", captured["prompt"])
        self.assertNotIn("noiseBBB", captured["prompt"])
        self.assertEqual(len(out["quotes"]), 1)
        self.assertEqual(invalid, 0)


class L2CapTest(unittest.TestCase):
    def test_normalize_keeps_summaries_beyond_6000(self):
        long_text = "甲" * 7000
        out, invalid = hub_llm._normalize_l2(
            {"title": "t", "summary": long_text, "decisions": "乙" * 2500, "ai_analysis": "",
             "entities": [], "tags": [], "quotes": []}, [(0, "user", "甲")])
        self.assertEqual(len(out["summary"]), 7000)
        self.assertEqual(len(out["decisions"]), 2500)
        self.assertEqual(hub_llm.L2_PROMPT_VERSION, "v21.2")


if __name__ == "__main__":
    unittest.main()
