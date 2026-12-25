"""Tests for config-driven direct API distillation backend (no network)."""
import io
import json
import sys
import unittest
from unittest import mock

BASE = __import__("pathlib").Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE / "src"))

from memory_hub import hub_config  # noqa: E402
from memory_hub.llm import hub_llm  # noqa: E402


class ApiBackendTest(unittest.TestCase):
    def test_pipeline_llm_selects_api_when_configured(self):
        with mock.patch.object(hub_config, "LLM_BACKEND", "api"), \
             mock.patch.object(hub_config, "LLM_KEY", "test-key"), \
             mock.patch.object(hub_config, "LLM_BASE", "https://example.test/openai/v1"), \
             mock.patch.object(hub_config, "LLM_MODEL", "fast-free"):
            llm = hub_llm.pipeline_llm()
            self.assertEqual(llm["backend"], "api")
            self.assertEqual(llm["base"], "https://example.test/openai/v1")
            self.assertEqual(llm["model"], "fast-free")
            self.assertEqual(llm["key"], "test-key")

    def test_pipeline_llm_defaults_to_opencode(self):
        with mock.patch.object(hub_config, "LLM_BACKEND", "opencode"):
            llm = hub_llm.pipeline_llm("m1", ["m2"])
            self.assertEqual(llm["backend"], "opencode")
            self.assertEqual(llm["model"], "m1")
            self.assertEqual(llm["fallback_models"], ["m2"])

    def test_call_llm_posts_openai_payload_with_ua(self):
        llm = {"backend": "api", "base": "https://example.test/openai/v1",
               "key": "test-key", "model": "m1", "session_id": "sess-123"}
        captured = {}

        class Resp:
            def read(self):
                return json.dumps({"choices": [{"message": {"content": '{"ok":true}'}}]}).encode("utf-8")
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        def fake_urlopen(req, timeout=30):
            captured["url"] = req.full_url
            captured["headers"] = dict(req.header_items())
            captured["body"] = json.loads(req.data.decode("utf-8"))
            return Resp()

        with mock.patch("memory_hub.llm.hub_llm.urllib.request.urlopen", side_effect=fake_urlopen):
            out = hub_llm.call_llm(llm, "SYS", "USR", max_tokens=100)
        self.assertEqual(out, '{"ok":true}')
        self.assertEqual(captured["url"], "https://example.test/openai/v1/chat/completions")
        self.assertEqual(captured["body"]["model"], "m1")
        self.assertEqual(captured["body"]["messages"], [
            {"role": "system", "content": "SYS"},
            {"role": "user", "content": "USR"},
        ])
        self.assertEqual(captured["headers"].get("X-opencode-session"), "sess-123")
        self.assertEqual(captured["headers"].get("User-agent"), "MemoryHubFramework/0.1")
        self.assertIn("Authorization", captured["headers"])

    def test_pipeline_llm_has_no_default_vendor_endpoint(self):
        with mock.patch.object(hub_config, "LLM_BACKEND", "api"), \
             mock.patch.object(hub_config, "LLM_KEY", "test-key"), \
             mock.patch.object(hub_config, "LLM_BASE", ""), \
             mock.patch.object(hub_config, "LLM_MODEL", ""), \
             mock.patch.object(hub_config, "MODEL_PRIMARY", ""), \
             mock.patch.object(hub_config, "LLM_SESSION_ID", ""):
            llm = hub_llm.pipeline_llm()
            self.assertEqual(llm["base"], "")
            self.assertTrue(llm["session_id"])
            self.assertEqual(llm["backend"], "api")
            with self.assertRaises(RuntimeError):
                hub_llm.call_llm(llm, "SYS", "USR")


if __name__ == "__main__":
    unittest.main()
