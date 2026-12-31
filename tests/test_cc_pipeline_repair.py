"""Offline regression tests for batch scheduling, Claude Code sync and health repair."""
import collections
import contextlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE / "src"))

from memory_hub import hub_config, hub_schema  # noqa: E402
from memory_hub.core import hub_ingest, source_adapters  # noqa: E402
from memory_hub.events import event_store  # noqa: E402
from memory_hub.llm import hub_llm  # noqa: E402
from memory_hub.managers import hub_coord, hub_wake  # noqa: E402
from memory_hub.pipeline import (  # noqa: E402
    auto_ops, health_check, l2_run, pipeline_common, reextract, state_maint, sync_cloud,
)

cc_sync = source_adapters.load_module("examples/adapters/claude_code/cc_sync.py")


class _TempHarness(unittest.TestCase):
    """Isolated DB/profiles/paths so no real system configuration is touched."""

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)
        self.db_path = self.root / "hub.db"
        self.profiles = self.root / "profiles"
        self.profiles.mkdir()
        self.data = self.root / "data"
        self.data.mkdir()
        self.backups = self.root / "backups"
        (self.backups / "daily").mkdir(parents=True)
        self.inbox = self.root / "inbox"
        self.inbox.mkdir()
        raw = sqlite3.connect(self.db_path)
        raw.execute("pragma journal_mode=WAL")
        hub_schema.ensure_schema(raw)
        raw.close()
        self.patches = [
            mock.patch.object(hub_config, "DATA_DIR", self.data),
            mock.patch.object(hub_config, "DB_PATH", self.db_path),
            mock.patch.object(hub_config, "PROFILES_DIR", self.profiles),
            mock.patch.object(hub_config, "BACKUPS_DIR", self.backups),
            mock.patch.object(hub_config, "BACKUP_DAILY_DIR", self.backups / "daily"),
            mock.patch.object(hub_config, "INBOX_DIR", self.inbox),
            mock.patch.object(hub_config, "LOCK_PATH", self.root / ".sync.lock"),
            mock.patch.object(hub_config, "V21_AUTO_LOCK", self.root / ".v21-auto.lock"),
            mock.patch.object(hub_config, "ALERT_LOG", self.root / "alerts.log"),
            mock.patch.object(hub_config, "INGEST_TRIGGER", self.root / ".ingest.trigger"),
            mock.patch.object(hub_config, "COORD_LOCK", self.root / ".coord.lock"),
            mock.patch.object(hub_config, "COORD_OWNER", self.root / ".coord.owner"),
            mock.patch.object(hub_config, "CLOUD_STATE_DB", self.root / "missing-cloud.db"),
            mock.patch.object(hub_config, "CHATGPT_DB", self.root / "missing-chatgpt.db"),
            mock.patch.object(hub_config, "OMNIHIST_DB", self.root / "missing-omni.db"),
            mock.patch.object(hub_config, "LLM_BACKEND", "api"),
            mock.patch.object(hub_config, "LLM_KEY", "test-key"),
            mock.patch.object(hub_config, "LLM_BASE", "https://offline.test/v1"),
            mock.patch.object(hub_config, "MODEL_PRIMARY", "fake-model"),
            mock.patch.object(hub_config, "MODEL_FALLBACK", "fake-fallback"),
            mock.patch.object(hub_config, "MODEL_LOW", ""),
            mock.patch.object(hub_config, "MODEL_FALLBACK_LOW", ""),
            mock.patch.object(hub_config, "MODEL_FAMILY", []),
            mock.patch.object(hub_config, "ENV_FILE", self.root / "missing.env"),
            mock.patch.object(hub_config, "GROWTH_ENABLED", False),
            mock.patch.object(auto_ops, "DB", self.db_path),
            mock.patch.object(auto_ops, "LOCK", self.root / ".v21-auto.lock"),
            mock.patch.object(auto_ops, "STATUS", self.profiles / "v21_auto_ops_state.json"),
            mock.patch.object(auto_ops, "ALERTS", self.root / "alerts.log"),
            mock.patch.object(auto_ops, "MODEL", "fake-model"),
            mock.patch.object(auto_ops, "FALLBACK", "fake-fallback"),
            mock.patch.object(auto_ops, "other_runners", return_value=[]),
            mock.patch.object(auto_ops, "mem_available_mb", return_value=4096),
            mock.patch.object(health_check, "ALERT_LOG", self.root / "alerts.log"),
            mock.patch.object(hub_llm, "L2_FAIL_LOG", self.profiles / "v21_l2_failures.jsonl"),
            mock.patch.object(reextract, "FAIL_LOG", self.profiles / "v21_reextract_failures.jsonl"),
        ]
        self.schedule_retry = mock.Mock(return_value=True)
        self.patches.append(mock.patch.object(hub_config, "schedule_retry", self.schedule_retry))
        fake_proc = mock.Mock()
        fake_proc.run = mock.Mock(return_value=subprocess.CompletedProcess([], 0, "{}", ""))
        fake_proc.TimeoutExpired = subprocess.TimeoutExpired
        self.patches.append(mock.patch.object(auto_ops, "subprocess", fake_proc))
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.td.cleanup()

    def _add_conversation(self, ext="t1") -> str:
        t0 = 1700000000.0
        msgs = [
            ("u1", 0, "user", t0, "我上周去示例公司面试，结果没有通过"),
            ("a1", 1, "assistant", t0 + 1, "了解，可以先整理面试反馈再继续投递其他岗位"),
        ]
        stats = collections.Counter()
        with closing(hub_ingest.connect(self.db_path)) as db:
            hub_ingest.merge(db, "codex", ext, "示例面试", t0, t0 + 1, msgs, f"batch:{ext}", stats)
            db.commit()
        return f"codex:{ext}"

    def _mark_daily_done(self) -> None:
        today = time.strftime("%Y-%m-%d")
        week = time.strftime("%G-W%V")
        with closing(hub_ingest.connect(self.db_path)) as db:
            state_maint.ensure_ops_schema(db)
            for key, val in (("last_restore_check", today), ("last_secret_scan", today),
                             ("last_mcp_report", today), ("last_l2_qc_week", week),
                             ("event_conv_state_backfill_done", "1")):
                state_maint.set_marker(db, key, val)
            db.commit()

    @staticmethod
    def _fake_l2_call(llm, system_prompt, user_prompt, max_tokens=500, timeout=35):
        return json.dumps({
            "title": "面试反馈", "summary": "用户面试未通过，准备继续投递。",
            "decisions": "", "ai_analysis": "", "entities": ["示例公司"], "tags": ["面试"],
            "quotes": [{"quote": "我上周去示例公司面试，结果没有通过", "role": "user"}],
        }, ensure_ascii=False)

    @staticmethod
    def _fake_event_call(llm, system_prompt, user_prompt, max_tokens=500, timeout=35):
        return json.dumps([{
            "event": "用户面试未通过", "entities": ["示例公司"], "kind": "result",
            "time": "", "status": "未通过", "quote": "我上周去示例公司面试，结果没有通过",
            "seq_range": [0, 0], "confidence": "high",
        }], ensure_ascii=False)

    def _run_auto(self, args: list[str]) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = auto_ops.main(args)
        return rc, out.getvalue()


class AutoOpsPipelineTest(_TempHarness):
    def test_parent_lease_executes_l2_and_reextract_work(self):
        self._add_conversation()
        self._mark_daily_done()
        with mock.patch.object(hub_llm, "call_llm", side_effect=self._fake_l2_call), \
             mock.patch.object(event_store, "call_llm", side_effect=self._fake_event_call):
            with hub_coord.batch_lease("distill", owner="parent-test") as lease:
                rc, _ = self._run_auto(["--rounds", "1", "--l2-limit", "2", "--event-limit", "2"])
                self.assertEqual(rc, 0)
                self.assertEqual(lease.owner, "parent-test")
                self.assertEqual(hub_coord.active_owner()["owner"], "parent-test")
        with closing(hub_ingest.connect(self.db_path)) as db:
            digest = db.execute(
                "select distill_mode, model from l2_digests where conversation_id=?", ("codex:t1",)
            ).fetchone()
            self.assertEqual(digest["distill_mode"], "llm")
            self.assertEqual(digest["model"], "fake-model")
            events = db.execute(
                "select event, quote from event_index where conversation_id=?", ("codex:t1",)
            ).fetchall()
            self.assertEqual([e["event"] for e in events], ["用户面试未通过"])
        summary = json.loads((self.profiles / "v21_auto_ops_state.json").read_text("utf-8"))
        self.assertEqual(summary["status"], "success")
        self.assertFalse(summary["backlog_remaining"])
        self.assertEqual(summary["rounds"][0]["l2_status"], "success")
        self.assertEqual(summary["rounds"][0]["event_status"], "success")
        self.assertEqual(summary["rounds"][0]["l2_processed"], 1)
        self.assertEqual(summary["rounds"][0]["event_processed"], 1)
        self.schedule_retry.assert_not_called()

    def test_cli_two_conversations_progress_and_registry(self):
        for ext in ("first", "second"):
            self._add_conversation(ext)
        self._mark_daily_done()
        with mock.patch.object(hub_llm, "call_llm", side_effect=self._fake_l2_call), \
             mock.patch.object(event_store, "call_llm", side_effect=self._fake_event_call), \
             contextlib.redirect_stdout(io.StringIO()):
            rc = auto_ops.cli(["--rounds", "1", "--l2-limit", "2", "--event-limit", "2"])
        self.assertEqual(rc, 0)
        with closing(hub_ingest.connect(self.db_path)) as db:
            for table in ("l2_digests", "event_index"):
                self.assertEqual({r[0] for r in db.execute(f"select conversation_id from {table}")},
                                 {"codex:first", "codex:second"})
        state = json.loads((self.profiles / "v21_auto_ops_state.json").read_text("utf-8"))
        self.assertEqual(state["status"], "success")
        self.assertFalse(state["backlog_remaining"])

    def test_maintenance_failure_not_reported_as_success(self):
        self._mark_daily_done()
        original = hub_wake.mark_pending("first")
        with mock.patch.object(auto_ops.state_maint, "maintain", side_effect=RuntimeError("offline failure")):
            rc, _ = self._run_auto(["--rounds", "1"])
        self.assertEqual(rc, 1)
        self.assertEqual(hub_wake.pending(), original)
        state_path = self.profiles / "v21_auto_ops_state.json"
        self.assertEqual(json.loads(state_path.read_text("utf-8"))["status"], "failed")
        with self.assertRaisesRegex(RuntimeError, "maintenance failed"):
            health_check.check_backlog(state_path)

    def test_later_ingest_trigger_survives_older_run(self):
        self._mark_daily_done()
        hub_wake.mark_pending("first")
        original = auto_ops.state_maint.maintain

        def concurrent_arrival(db):
            hub_wake.mark_pending("second")
            return original(db)

        with mock.patch.object(auto_ops.state_maint, "maintain", side_effect=concurrent_arrival):
            self.assertEqual(self._run_auto(["--rounds", "1"])[0], 0)
        self.assertEqual(hub_wake.pending()["reason"], "second")
        self.assertEqual(self._run_auto(["--rounds", "1"])[0], 0)
        self.assertIsNone(hub_wake.pending())

    def test_independent_process_is_blocked_by_held_lease(self):
        self._add_conversation()
        with hub_coord.batch_lease("distill", owner="parent-test"):
            with self.assertRaises(hub_coord.LeaseBusy):
                with hub_coord.batch_lease("distill", owner="intruder"):
                    pass
            env = os.environ.copy()
            env.update({
                "MEMORY_HUB_DATA": str(self.data),
                "MEMORY_HUB_DB": str(self.db_path),
                "MEMORY_HUB_PROFILES": str(self.profiles),
                "MEMORY_HUB_COORD_LOCK": str(self.root / ".coord.lock"),
                "MEMORY_HUB_COORD_OWNER": str(self.root / ".coord.owner"),
                "MEMORY_HUB_V21_LOCK": str(self.root / ".v21-auto.lock"),
                "MEMORY_HUB_LOCK": str(self.root / ".sync.lock"),
                "MEMORY_HUB_ALERT_LOG": str(self.root / "alerts.log"),
                "MEMORY_HUB_INGEST_TRIGGER": str(self.root / ".ingest.trigger"),
                "MEMORY_HUB_BACKUPS": str(self.backups),
                "MEMORY_HUB_INBOX": str(self.inbox),
                "MEMORY_HUB_CLOUD_STATE_DB": str(self.root / "missing-cloud.db"),
                "MEMORY_HUB_CHATGPT_DB": str(self.root / "missing-chatgpt.db"),
                "MEMORY_HUB_OMNIHIST_DB": str(self.root / "missing-omni.db"),
                "MEMORY_HUB_LLM_BACKEND": "api",
                "MEMORY_HUB_LLM_KEY": "test-key",
                "MEMORY_HUB_LLM_BASE": "https://offline.test/v1",
                "MEMORY_HUB_MODEL": "fake-model",
                "PYTHONIOENCODING": "utf-8",
            })
            env.pop("PYTHONPATH", None)
            proc = subprocess.run(
                [sys.executable, str(BASE / "mh.py"), "l2", "--", "--db", str(self.db_path),
                 "--limit", "1", "--models", "fake-model"],
                cwd=str(self.root), env=env, capture_output=True, text=True, encoding="utf-8", timeout=60,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("distill lease busy", proc.stdout)
            self.assertEqual(hub_coord.active_owner()["owner"], "parent-test")
        with closing(hub_ingest.connect(self.db_path)) as db:
            self.assertEqual(db.execute("select count(*) from l2_digests where distill_mode='llm'").fetchone()[0], 0)
            self.assertEqual(db.execute("select count(*) from event_reextract_v21").fetchone()[0], 0)

    def test_zero_progress_retry_official_entry_and_health_report(self):
        self._add_conversation()
        self._mark_daily_done()

        def boom(*args, **kwargs):
            raise RuntimeError("offline model failure")

        state_path = self.profiles / "v21_auto_ops_state.json"
        with mock.patch.object(hub_llm, "call_llm", side_effect=boom), \
             mock.patch.object(event_store, "call_llm", side_effect=boom), \
             mock.patch.object(l2_run.time, "sleep", lambda *_: None):
            rc1, _ = self._run_auto(["--rounds", "1", "--l2-limit", "1", "--event-limit", "1",
                                     "--time-budget", "60"])
            first = json.loads(state_path.read_text("utf-8"))
            self.assertEqual(first["status"], "failed")
            self.assertTrue(first["zero_progress"])
            self.assertEqual(first["consecutive_zero_progress"], 1)
            self.assertEqual(first["rounds"][0]["l2_status"], "failed")
            health_check.check_backlog()
            rc2, _ = self._run_auto(["--rounds", "1", "--l2-limit", "1", "--event-limit", "1",
                                     "--time-budget", "60"])
            second = json.loads(state_path.read_text("utf-8"))
        self.assertEqual((rc1, rc2), (1, 1))
        self.assertEqual(second["consecutive_zero_progress"], 2)
        self.assertEqual(self.schedule_retry.call_count, 2)
        retry_cmd = self.schedule_retry.call_args_list[0][0][0]
        self.assertEqual(Path(retry_cmd[1]), BASE / "mh.py")
        self.assertEqual(retry_cmd[2], "auto")
        self.assertIn("--", retry_cmd)
        self.assertNotIn("-m", retry_cmd)
        with self.assertRaises(RuntimeError):
            health_check.check_backlog()
        state_path.write_text(json.dumps({
            "status": "success", "backlog_remaining": False, "zero_progress": False,
            "consecutive_zero_progress": 0,
        }), encoding="utf-8")
        health_check.check_backlog()

    def test_cli_cmd_runs_from_src_layout_without_pythonpath(self):
        cmd = hub_config.cli_cmd("auto", "--help")
        self.assertEqual(Path(cmd[1]), BASE / "mh.py")
        self.assertEqual(cmd[2], "auto")
        env = os.environ.copy()
        env.update({
            "MEMORY_HUB_DATA": str(self.data),
            "MEMORY_HUB_DB": str(self.db_path),
            "MEMORY_HUB_PROFILES": str(self.profiles),
            "PYTHONIOENCODING": "utf-8",
        })
        env.pop("PYTHONPATH", None)
        proc = subprocess.run(cmd, cwd=str(self.root), env=env, capture_output=True,
                              text=True, encoding="utf-8", timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("usage", proc.stdout.lower())

    def test_zero_row_update_releases_sqlite_write_lock(self):
        with closing(hub_ingest.connect(self.db_path)) as db:
            self.assertEqual(pipeline_common.mark_l2_pending_stale(db), 0)
            self.assertFalse(db.in_transaction)
            with closing(sqlite3.connect(self.db_path, timeout=0.5)) as other:
                other.execute("begin immediate")
                other.rollback()

    def test_skip_llm_reports_skipped_without_retry(self):
        self._add_conversation()
        self._mark_daily_done()
        rc, _ = self._run_auto(["--skip-llm", "--rounds", "1"])
        self.assertEqual(rc, 0)
        summary = json.loads((self.profiles / "v21_auto_ops_state.json").read_text("utf-8"))
        self.assertEqual(summary["status"], "skipped")
        self.assertFalse(summary["retry_scheduled"])
        self.schedule_retry.assert_not_called()


class ReextractExplicitListTest(_TempHarness):
    def test_cids_file_does_not_need_private_targets_file(self):
        cid = self._add_conversation()
        targets = self.profiles / "v21_reextract_targets.json"
        self.assertFalse(targets.exists())
        cids = self.root / "cids.json"
        cids.write_text(json.dumps([cid]), encoding="utf-8")
        with mock.patch.object(event_store, "call_llm", side_effect=self._fake_event_call), \
             contextlib.redirect_stdout(io.StringIO()):
            res = reextract.run(["--db", str(self.db_path), "--cids-file", str(cids),
                                 "--model", "fake-model", "--fallback-models", ""])
        self.assertEqual(res["rc"], 0)
        self.assertEqual(res["status"], "success")
        self.assertEqual(res["processed"], 1)
        self.assertFalse(targets.exists())
        with closing(hub_ingest.connect(self.db_path)) as db:
            row = db.execute("select status, kept from event_reextract_v21 where cid=?", (cid,)).fetchone()
            self.assertEqual(row["status"], "done")
            self.assertGreaterEqual(row["kept"], 1)
            self.assertEqual(db.execute("select count(*) from event_index where conversation_id=?", (cid,)).fetchone()[0], 1)
        with mock.patch.object(event_store, "call_llm", side_effect=self._fake_event_call), \
             contextlib.redirect_stdout(io.StringIO()):
            again = reextract.run(["--db", str(self.db_path), "--cids-file", str(cids),
                                   "--model", "fake-model", "--fallback-models", ""])
        self.assertEqual(again["status"], "skipped")
        self.assertEqual(again["processed"], 0)


class ClaudeCodeSyncTest(_TempHarness):
    def _write_jsonl(self, projects: Path, name: str, records: list[dict]) -> Path:
        slug = projects / "C--synthetic"
        slug.mkdir(parents=True, exist_ok=True)
        path = slug / name
        path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records), encoding="utf-8")
        return path

    def test_machine_messages_filtered_but_human_text_kept(self):
        projects = self.root / "cc-projects"
        projects.mkdir()
        self._write_jsonl(projects, "session-a.jsonl", [
            {"type": "user", "uuid": "u1", "sessionId": "session-a",
             "timestamp": "2026-12-25T10:00:00Z",
             "message": {"role": "user", "content": "请帮我看看 task-notification 标签在 Claude Code 里是什么意思"}},
            {"type": "user", "uuid": "m1", "sessionId": "session-a",
             "timestamp": "2026-12-25T10:00:01Z",
             "message": {"role": "user", "content": "<task-notification>\n<task-id>task-1</task-id>\n"
                                                     "<status>completed</status>\n</task-notification>"}},
            {"type": "user", "uuid": "m2", "sessionId": "session-a",
             "timestamp": "2026-12-25T10:00:02Z",
             "message": {"role": "user", "content": [
                 {"type": "text", "text": "<system-reminder>internal machine reminder</system-reminder>"}]}},
            {"type": "user", "uuid": "u2", "sessionId": "session-a",
             "timestamp": "2026-12-25T10:00:03Z",
             "message": {"role": "user", "content": [
                 {"type": "text", "text": "这是正常人话，帮我整理一下"},
                 {"type": "text", "text": "<local-command-stdout>raw machine output</local-command-stdout>"}]}},
            {"type": "assistant", "uuid": "a1", "sessionId": "session-a",
             "timestamp": "2026-12-25T10:00:04Z",
             "message": {"role": "assistant", "content": [{"type": "text", "text": "正常回答内容"}]}},
            {"type": "assistant", "uuid": "m3", "sessionId": "session-a",
             "timestamp": "2026-12-25T10:00:05Z",
             "message": {"role": "assistant", "content": "<task-notification>assistant machine</task-notification>"}},
        ])
        with closing(hub_ingest.connect(self.db_path)) as db:
            stats = cc_sync.run(projects=projects, db=db)
            self.assertEqual(stats["new_rows"], 3)
            rows = db.execute(
                "select external_id, body from messages where conversation_id=? order by seq",
                ("claude-code:session-a",),
            ).fetchall()
        self.assertEqual([r["external_id"] for r in rows], ["u1", "u2", "a1"])
        bodies = [r["body"] for r in rows]
        self.assertIn("task-notification 标签", bodies[0])
        self.assertEqual(bodies[1], "这是正常人话，帮我整理一下")
        self.assertEqual(bodies[2], "正常回答内容")
        for forbidden in ("task-1", "internal machine reminder", "raw machine output", "assistant machine"):
            self.assertFalse(any(forbidden in b for b in bodies), forbidden)

    def test_sync_cloud_wakes_once_after_cc_commit_and_skips_noop(self):
        projects = self.root / "cc-projects"
        projects.mkdir()
        self._write_jsonl(projects, "session-s1.jsonl", [
            {"type": "user", "uuid": "u1", "sessionId": "s1",
             "timestamp": "2026-12-25T11:00:00Z",
             "message": {"role": "user", "content": "今天新增的 Claude Code 人话"}},
        ])
        wake_seen = []

        def fake_wake():
            with closing(hub_ingest.connect(self.db_path)) as check:
                n = check.execute(
                    "select count(*) from messages where conversation_id=?", ("claude-code:s1",)
                ).fetchone()[0]
                wake_seen.append(n)
            return True

        with mock.patch.object(sync_cloud, "connect", side_effect=lambda: hub_ingest.connect(self.db_path)), \
             mock.patch.object(hub_wake, "wake_runner", side_effect=fake_wake), \
             mock.patch.dict(os.environ, {"MEMORY_HUB_CC_PROJECTS": str(projects)}), \
             contextlib.redirect_stdout(io.StringIO()):
            sync_cloud.main()
        self.assertEqual(wake_seen, [1])
        Path(hub_config.INGEST_TRIGGER).unlink(missing_ok=True)
        with mock.patch.object(sync_cloud, "connect", side_effect=lambda: hub_ingest.connect(self.db_path)), \
             mock.patch.object(hub_wake, "wake_runner", side_effect=fake_wake), \
             mock.patch.dict(os.environ, {"MEMORY_HUB_CC_PROJECTS": str(projects)}), \
             contextlib.redirect_stdout(io.StringIO()):
            sync_cloud.main()
        self.assertEqual(wake_seen, [1])
        self.assertFalse(Path(hub_config.INGEST_TRIGGER).exists())

        cloud_db = self.root / "cloud-state.db"
        raw = sqlite3.connect(cloud_db)
        raw.executescript(
            "create table sessions(id text, title text, started_at real, ended_at real);"
            "create table messages(id text, session_id text, role text, timestamp real, content text);"
        )
        raw.execute("insert into sessions values('c1', '云会话', 1700000000, 1700000001)")
        raw.execute("insert into messages values('cm1', 'c1', 'user', 1700000000, '云端新增用户消息')")
        raw.commit()
        raw.close()
        self._write_jsonl(projects, "session-s2.jsonl", [
            {"type": "user", "uuid": "u2", "sessionId": "s2",
             "timestamp": "2026-12-25T11:05:00Z",
             "message": {"role": "user", "content": "第二个新增会话"}},
        ])
        with mock.patch.object(hub_config, "CLOUD_STATE_DB", cloud_db), \
             mock.patch.object(sync_cloud, "connect", side_effect=lambda: hub_ingest.connect(self.db_path)), \
             mock.patch.object(hub_wake, "wake_runner", side_effect=fake_wake), \
             mock.patch.dict(os.environ, {"MEMORY_HUB_CC_PROJECTS": str(projects)}), \
             contextlib.redirect_stdout(io.StringIO()):
            sync_cloud.main()
        self.assertEqual(len(wake_seen), 2)
        with closing(hub_ingest.connect(self.db_path)) as db:
            ids = {r[0] for r in db.execute("select id from conversations").fetchall()}
            self.assertIn("cloud-main:c1", ids)
            self.assertIn("claude-code:s2", ids)


class HealthBacklogTest(_TempHarness):
    def test_backlog_with_consecutive_zero_progress_fails_and_healthy_passes(self):
        state = self.profiles / "v21_auto_ops_state.json"
        state.write_text(json.dumps({
            "status": "failed", "backlog_remaining": True,
            "l2_pending_after": 2, "event_pending_after": 1, "consecutive_zero_progress": 2,
        }), encoding="utf-8")
        with self.assertRaises(RuntimeError):
            health_check.check_backlog()
        state.write_text(json.dumps({"status": "failed", "backlog_remaining": True,
                                     "consecutive_zero_progress": 1}), encoding="utf-8")
        health_check.check_backlog()
        state.write_text(json.dumps({"status": "success", "backlog_remaining": False,
                                     "consecutive_zero_progress": 4}), encoding="utf-8")
        health_check.check_backlog()
        with mock.patch.object(health_check, "check_api"), \
             mock.patch.object(health_check, "check_backup"), \
             mock.patch.object(health_check, "check_disk"), \
             mock.patch.object(health_check, "check_units"), \
             mock.patch.object(health_check, "notify", return_value="no_webhook"), \
             contextlib.redirect_stdout(io.StringIO()) as out, \
             contextlib.redirect_stderr(io.StringIO()):
            state.write_text(json.dumps({
                "status": "no_progress", "backlog_remaining": True,
                "l2_pending_after": 1, "event_pending_after": 2, "consecutive_zero_progress": 3,
            }), encoding="utf-8")
            rc = health_check.main()
        self.assertEqual(rc, 1)
        self.assertIn("backlog", out.getvalue())
        state.unlink()
        health_check.check_backlog()


if __name__ == "__main__":
    unittest.main()
