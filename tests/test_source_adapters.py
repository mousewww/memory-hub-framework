"""Tests for the pluggable memory-source adapter registry."""
import os
import sys
import unittest
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE / "src"))

from memory_hub import hub_config  # noqa: E402
from memory_hub.core import source_adapters  # noqa: E402


class SourceAdapterTest(unittest.TestCase):
    def test_allowlist_default_is_derived_from_registry(self):
        if os.environ.get("MEMORY_HUB_ALLOWED_SOURCES"):
            self.skipTest("explicit allowlist configured in environment")
        self.assertEqual(set(hub_config.ALLOWED_SOURCES), set(source_adapters.adapter_names()))

    def test_registered_adapter_metadata(self):
        chatgpt = source_adapters.get("chatgpt")
        self.assertEqual(chatgpt.handler, "sqlite")
        self.assertEqual(chatgpt.path(), hub_config.CHATGPT_DB)
        claude = source_adapters.get("claude-code")
        self.assertTrue(claude.experimental)
        self.assertEqual(claude.handler, "jsonl")
        self.assertEqual(claude.module, "examples/adapters/claude_code/cc_sync.py")
        self.assertIsNone(source_adapters.get("codex").path())
        self.assertTrue(callable(source_adapters.load_module(claude.module).run))

    def test_duplicate_or_empty_registration_rejected(self):
        with self.assertRaises(ValueError):
            source_adapters.register(source_adapters.SourceAdapter("chatgpt", "dup"))
        with self.assertRaises(ValueError):
            source_adapters.register(source_adapters.SourceAdapter("", "empty"))


if __name__ == "__main__":
    unittest.main()
