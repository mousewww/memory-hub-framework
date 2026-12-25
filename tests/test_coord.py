"""Tests for single-owner task coordination, stale recovery and trigger dedupe."""
import json
import os
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE / "src"))

from memory_hub import hub_config  # noqa: E402
from memory_hub.managers import hub_coord  # noqa: E402
from memory_hub.core import hub_core  # noqa: E402
from memory_hub.managers import hub_wake  # noqa: E402


class CoordTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        root = Path(self.td.name)
        self.db = root / "c.db"
        with closing(hub_core.open_db(self.db)) as c:
            hub_coord.ensure_schema(c, commit=True)
        self.patches = [
            mock.patch.object(hub_config, "DATA_DIR", root),
            mock.patch.object(hub_config, "DB_PATH", self.db),
            mock.patch.object(hub_config, "COORD_LOCK", root / ".coord.lock"),
            mock.patch.object(hub_config, "COORD_OWNER", root / ".coord.owner"),
            mock.patch.object(hub_config, "INGEST_TRIGGER", root / ".ingest.trigger"),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.td.cleanup()

    def test_single_owner_and_release(self):
        self.assertTrue(hub_coord.should_run("distill"))
        with hub_coord.batch_lease("distill", owner="A") as lease:
            self.assertEqual(lease.stage, "distill")
            self.assertEqual(hub_coord.active_owner()["owner"], "A")
            self.assertFalse(hub_coord.should_run("critic"))
            with self.assertRaises(hub_coord.LeaseBusy):
                with hub_coord.batch_lease("critic", owner="C"):
                    pass
        self.assertIsNone(hub_coord.active_owner())
        self.assertTrue(hub_coord.should_run("critic"))
        events = [e["event"] for e in hub_coord.recent_events()]
        self.assertIn("acquired", events)
        self.assertIn("released", events)

    def test_stale_lease_recovery_on_dead_pid(self):
        hub_config.COORD_OWNER.parent.mkdir(parents=True, exist_ok=True)
        hub_config.COORD_OWNER.write_text(json.dumps({
            "owner": "dead:A", "pid": 999999, "stage": "distill",
            "started_at": time.time() - 10, "heartbeat_at": time.time() - 10,
            "expires_at": time.time() + 3600,
        }), encoding="utf-8")
        with hub_coord.batch_lease("critic", owner="C") as lease:
            self.assertEqual(lease.stage, "critic")
        events = [e["event"] for e in hub_coord.recent_events()]
        self.assertIn("stale_recovered", events)

    def test_expired_lease_recovery_and_heartbeat(self):
        hub_config.COORD_OWNER.parent.mkdir(parents=True, exist_ok=True)
        hub_config.COORD_OWNER.write_text(json.dumps({
            "owner": "old:A", "pid": os.getpid(), "stage": "distill",
            "started_at": time.time() - 5000, "heartbeat_at": time.time() - 5000,
            "expires_at": time.time() - 10,
        }), encoding="utf-8")
        with hub_coord.batch_lease("distill", owner="A2") as lease:
            lease.heartbeat(ttl_s=7200)
            self.assertGreater(hub_coord.active_owner()["expires_at"], time.time() + 7000)

    def test_trigger_consumed_once_under_lock(self):
        hub_wake.mark_pending("sync", 2)
        rec = hub_coord.consume_trigger()
        self.assertEqual(rec["count"], 2)
        self.assertIsNone(hub_coord.consume_trigger())
        self.assertIn("trigger_consumed", [e["event"] for e in hub_coord.recent_events()])

    def test_wake_skipped_while_manager_active(self):
        with hub_coord.batch_lease("distill", owner="A"):
            with mock.patch("subprocess.run") as run:
                self.assertFalse(hub_wake.wake_runner())
                run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
