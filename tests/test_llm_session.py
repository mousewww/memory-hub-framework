"""On-demand opencode host and ingest wake hook tests (no real subprocesses)."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE / "src"))

from memory_hub import hub_config  # noqa: E402
from memory_hub.llm import hub_llm  # noqa: E402
from memory_hub.managers import hub_wake  # noqa: E402
from memory_hub.llm import llm_session  # noqa: E402


class HostModeTest(unittest.TestCase):
    def test_standalone_host_adds_flag(self):
        with llm_session.opencode_host("standalone") as h:
            self.assertEqual(h.mode, "standalone")
            self.assertEqual(h.extra_args, ["--standalone"])
            self.assertIsNone(h.proc)

    def test_daemon_host_adds_nothing(self):
        with llm_session.opencode_host("daemon") as h:
            self.assertEqual(h.mode, "daemon")
            self.assertEqual(h.extra_args, [])

    def test_api_mode_spawns_no_opencode_host(self):
        from memory_hub import hub_config

        with mock.patch.object(hub_config, "LLM_BACKEND", "api"), \
             mock.patch.object(hub_config, "LLM_KEY", "test-key"), \
             mock.patch.object(llm_session, "_start_temp_server") as start:
            with llm_session.opencode_host("batch") as h:
                self.assertEqual(h.mode, "api")
                self.assertEqual(h.extra_args, [])
                self.assertIsNone(h.proc)
            start.assert_not_called()

    def test_batch_host_starts_and_stops_temp_server(self):
        fake = mock.Mock()
        fake.poll.return_value = None
        with mock.patch.object(llm_session, "_start_temp_server", return_value=fake) as start, \
             mock.patch.object(llm_session, "_wait_ready", return_value=True) as ready, \
             mock.patch.object(llm_session, "_terminate") as stop:
            with llm_session.opencode_host("batch") as h:
                self.assertEqual(h.mode, "batch")
                self.assertEqual(h.extra_args[:1], ["--server"])
                self.assertTrue(h.url.startswith("http://127.0.0.1:"))
                self.assertTrue(os.environ.get("MEMORY_HUB_LLM_SERVER_URL", "").startswith("http://"))
            start.assert_called_once()
            ready.assert_called_once()
            stop.assert_called_once_with(fake)
            self.assertNotIn("MEMORY_HUB_LLM_SERVER_URL", os.environ)

    def test_batch_falls_back_to_standalone_when_server_fails(self):
        with mock.patch.object(llm_session, "_start_temp_server", side_effect=OSError("no binary")):
            with llm_session.opencode_host("batch") as h:
                self.assertEqual(h.mode, "standalone")
                self.assertEqual(h.extra_args, ["--standalone"])

    def test_run_opencode_attaches_standalone_flag(self):
        calls = []

        def fake_run(cmd, **kw):
            calls.append((cmd, kw))
            return mock.Mock(returncode=0, stdout='{"ok":true}', stderr="")

        with llm_session.opencode_host("standalone"), \
             mock.patch.object(hub_llm.subprocess, "run", side_effect=fake_run):
            out = hub_llm.run_opencode("m1", "p", timeout=5)
        self.assertEqual(out.strip(), '{"ok":true}')
        self.assertIn("--standalone", calls[0][0])
        self.assertIn("--agent", calls[0][0])

    def test_run_opencode_attaches_server_url_and_password(self):
        fake = mock.Mock()
        fake.poll.return_value = None
        calls = []

        def fake_run(cmd, **kw):
            calls.append((cmd, kw))
            return mock.Mock(returncode=0, stdout='{"ok":true}', stderr="")

        with mock.patch.object(llm_session, "_start_temp_server", return_value=fake), \
             mock.patch.object(llm_session, "_wait_ready", return_value=True), \
             mock.patch.object(llm_session, "_terminate"), \
             mock.patch.object(hub_llm.subprocess, "run", side_effect=fake_run):
            with llm_session.opencode_host("batch") as h:
                hub_llm.run_opencode("m1", "p", timeout=5)
        cmd, kw = calls[0]
        self.assertEqual(cmd[cmd.index("--server") + 1], h.url)
        self.assertTrue(kw["env"].get("OPENCODE_SERVER_PASSWORD"))

    def test_child_inherits_server_from_env(self):
        with mock.patch.object(llm_session.os.environ, "get",
                               side_effect=lambda k, d=None: {
                                   "MEMORY_HUB_LLM_SERVER_URL": "http://127.0.0.1:43210",
                                   "MEMORY_HUB_LLM_SERVER_PASSWORD": "secret",
                               }.get(k, d)):
            h = llm_session.current_host()
            self.assertEqual(h.extra_args, ["--server", "http://127.0.0.1:43210"])
            self.assertEqual(h.env["OPENCODE_SERVER_PASSWORD"], "secret")


class WakeTest(unittest.TestCase):
    def test_mark_and_consume_trigger(self):
        with tempfile.TemporaryDirectory() as td:
            trig = Path(td) / ".ingest.trigger"
            with mock.patch.object(hub_config, "INGEST_TRIGGER", trig):
                hub_wake.mark_pending("sync", 3)
                self.assertTrue(trig.is_file())
                self.assertEqual(hub_wake.pending()["count"], 3)
                rec = hub_wake.consume()
                self.assertEqual(rec["reason"], "sync")
                self.assertFalse(trig.exists())

    def test_on_ingest_marks_and_wakes(self):
        with mock.patch.object(hub_wake, "mark_pending") as mark, \
             mock.patch.object(hub_wake, "wake_runner", return_value=True) as wake:
            self.assertTrue(hub_wake.on_ingest({"new": 2}, reason="sync"))
            mark.assert_called_once_with(reason="sync", count=2)
            wake.assert_called_once()


if __name__ == "__main__":
    unittest.main()
