"""Facade compatibility and size guardrails after large-module splitting."""
import sys
import unittest
from pathlib import Path
from unittest import mock

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE / "src"))

from memory_hub.events import event_build, event_search, event_store  # noqa: E402
from memory_hub.llm import hub_llm, llm_checkpoint, llm_distill, llm_prompts, llm_transcript  # noqa: E402
from memory_hub.server import mcp_server, tools_catalog  # noqa: E402


class ModuleSplitTest(unittest.TestCase):
    def test_facade_symbols_match_submodules(self):
        self.assertIs(hub_llm.L2_FULL_SYSTEM, llm_prompts.L2_FULL_SYSTEM)
        self.assertIs(hub_llm.transcript_segments, llm_transcript.transcript_segments)
        self.assertIs(hub_llm._ckpt_open, llm_checkpoint._ckpt_open)
        self.assertIs(event_build.ensure_event_schema, event_store.ensure_event_schema)
        self.assertIs(event_build.search_events, event_search.search_events)
        self.assertIs(mcp_server.TOOLS, tools_catalog.TOOLS)

    def test_distill_uses_facade_patchpoints(self):
        calls = []

        def fake_retry(*args, **kwargs):
            calls.append(args)
            raise hub_llm.ContextLimitError("stop")

        with mock.patch.object(hub_llm, "_call_json_retry", side_effect=fake_retry):
            with self.assertRaises(hub_llm.ContextLimitError):
                llm_distill._segment_notes({}, "HEAD", "SEG", 0, 1)
        self.assertEqual(len(calls), 1)

    def test_no_oversized_source_files(self):
        src = BASE / "src" / "memory_hub"
        big = [(str(f.relative_to(src)), len(f.read_text("utf-8").splitlines()))
               for f in src.rglob("*.py") if len(f.read_text("utf-8").splitlines()) > 600]
        self.assertEqual(big, [], f"source files over 600 lines: {big}")


if __name__ == "__main__":
    unittest.main()
