"""Optional tool-plugin hook: private extensions never break built-in tools."""
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE / "src"))

from memory_hub import hub_config, hub_schema  # noqa: E402
from memory_hub.server import mcp_server, tools_catalog  # noqa: E402

PLUGIN_SOURCE = '''\
import os
from memory_hub.server.tools_catalog import register_tool

def _target():
    return os.environ.get("MEMORY_HUB_FAKE_TIME_DB", "")

def _available():
    p = _target()
    if not p or not os.path.isfile(p):
        return False
    try:
        with open(p, "rb") as fh:
            fh.read(1)
    except OSError:
        return False
    return True

def _handler(db_path, args):
    with open(_target(), "r", encoding="utf-8") as fh:
        return {"content": [{"type": "text", "text": fh.read()}]}

register_tool({"name": "private_time_probe", "description": "anonymous offline probe",
               "inputSchema": {"type": "object", "properties": {}}},
              _handler, available=_available)
'''


class ToolPluginTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)
        self._reset()

    def tearDown(self):
        self._reset()
        self.td.cleanup()

    def _reset(self):
        tools_catalog._PLUGIN_TOOLS.clear()
        tools_catalog._PLUGIN_HANDLERS.clear()
        tools_catalog._PLUGIN_LOADED.clear()
        for name in list(sys.modules):
            if name.startswith("memory_hub_tool_plugin_"):
                sys.modules.pop(name, None)

    def _public_names(self):
        return {t["name"] for t in tools_catalog.TOOLS}

    def _fresh_db(self):
        path = self.root / "hub.db"
        raw = sqlite3.connect(path)
        hub_schema.ensure_schema(raw)
        raw.commit()
        raw.close()
        return path

    def _plugin(self):
        path = self.root / "time_probe_plugin.py"
        path.write_text(PLUGIN_SOURCE, encoding="utf-8")
        return path

    def test_unconfigured_and_missing_plugin_leave_core_tools_intact(self):
        with mock.patch.object(hub_config, "TOOL_PLUGINS", []):
            names = {t["name"] for t in tools_catalog.available_tools()}
        self.assertTrue(self._public_names() <= names)
        self.assertNotIn("private_time_probe", names)

        missing = str(self.root / "missing_plugin.py")
        with mock.patch.object(hub_config, "TOOL_PLUGINS", [missing]), \
                mock.patch("memory_hub.core.hub_errors.warn") as warn:
            names = {t["name"] for t in tools_catalog.available_tools()}
        self.assertTrue(self._public_names() <= names)
        self.assertNotIn("private_time_probe", names)
        self.assertTrue(warn.called)

    def test_partially_failing_plugin_is_rolled_back(self):
        bad = self.root / "half_plugin.py"
        bad.write_text(
            "from memory_hub.server.tools_catalog import register_tool\n"
            "register_tool({'name':'half_tool','description':'x','inputSchema':{'type':'object'}},"
            " lambda db, args: {'content': []})\n"
            "raise RuntimeError('boom')\n",
            encoding="utf-8",
        )
        with mock.patch.object(hub_config, "TOOL_PLUGINS", [str(bad)]), \
                mock.patch("memory_hub.core.hub_errors.warn") as warn:
            names = {t["name"] for t in tools_catalog.available_tools()}
            self.assertNotIn("half_tool", names)
            self.assertFalse(tools_catalog.has_plugin_tool("half_tool"))
        self.assertTrue(warn.called)

    def test_direct_calls_recheck_availability_before_running_handler(self):
        handler = mock.Mock(return_value={"content": []})
        ready = mock.Mock(side_effect=[True, False, RuntimeError("offline")])
        name = "conditional_tool"
        db_path = self._fresh_db()
        tools_catalog.register_tool({"name": name, "description": "probe", "inputSchema": {"type": "object"}},
                                    handler, available=ready)
        with mock.patch.object(hub_config, "TOOL_PLUGINS", []), mock.patch.object(mcp_server, "_log_mcp_call"):
            self.assertIn(name, {t["name"] for t in tools_catalog.available_tools()})
            for _ in range(2):
                with self.assertRaisesRegex(OSError, "Tool unavailable"):
                    mcp_server.handle_tool(db_path, name, {})
        handler.assert_not_called()

    def test_readable_plugin_is_listed_and_callable(self):
        plugin = self._plugin()
        source = self.root / "time-source.txt"
        source.write_text("offline-time-sample", encoding="utf-8")
        db_path = self._fresh_db()
        with mock.patch.object(hub_config, "TOOL_PLUGINS", [str(plugin)]), \
                mock.patch.object(hub_config, "PROFILES_DIR", self.root / "profiles"), \
                mock.patch.object(hub_config, "DB_PATH", db_path), \
                mock.patch.dict(os.environ, {"MEMORY_HUB_FAKE_TIME_DB": str(source)}):
            names = {t["name"] for t in tools_catalog.available_tools()}
            self.assertIn("private_time_probe", names)
            self.assertTrue(self._public_names() <= names)
            res = mcp_server.handle_tool(db_path, "private_time_probe", {})
            self.assertEqual(res["content"][0]["text"], "offline-time-sample")
            core = mcp_server.handle_tool(db_path, "memory_sync_status", {})
            self.assertIn("content", core)

    def test_missing_path_and_permission_error_do_not_break_other_tools(self):
        plugin = self._plugin()
        db_path = self._fresh_db()
        missing = str(self.root / "missing-time.txt")
        with mock.patch.object(hub_config, "TOOL_PLUGINS", [str(plugin)]), \
                mock.patch.object(hub_config, "PROFILES_DIR", self.root / "profiles"), \
                mock.patch.object(hub_config, "DB_PATH", db_path):
            # Unconfigured / missing path: plugin hidden, built-ins still work.
            with mock.patch.dict(os.environ, {"MEMORY_HUB_FAKE_TIME_DB": missing}):
                names = {t["name"] for t in tools_catalog.available_tools()}
                self.assertNotIn("private_time_probe", names)
                self.assertTrue(self._public_names() <= names)
                core = mcp_server.handle_tool(db_path, "memory_sync_status", {})
                self.assertIn("content", core)
            # Permission-denied / unreadable source: hidden and call error isolated.
            with mock.patch.dict(os.environ, {"MEMORY_HUB_FAKE_TIME_DB": str(self.root)}):
                names = {t["name"] for t in tools_catalog.available_tools()}
                self.assertNotIn("private_time_probe", names)
                with mock.patch.object(mcp_server, "_log_mcp_call"):
                    with self.assertRaises(OSError):
                        mcp_server.handle_tool(db_path, "private_time_probe", {})
                core = mcp_server.handle_tool(db_path, "memory_sync_status", {})
                self.assertIn("content", core)


if __name__ == "__main__":
    unittest.main()
