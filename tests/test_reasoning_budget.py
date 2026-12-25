"""Tests for models whose reasoning consumes the whole max_tokens budget."""
import json
import sys
import unittest
from unittest import mock

BASE = Path = __import__("pathlib").Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE / "src"))

from memory_hub import hub_config  # noqa: E402
from memory_hub.llm import hub_llm  # noqa: E402


class ReasoningBudgetTest(unittest.TestCase):
    def test_empty_content_with_reasoning_retries_with_larger_budget(self):
        calls = []

        class Resp:
            def __init__(self, data):
                self._data = json.dumps(data).encode()
            def read(self):
                return self._data
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        def fake_urlopen(req, timeout=30):
            payload = json.loads(req.data.decode())
            calls.append(payload["max_tokens"])
            if len(calls) == 1:
                return Resp({"choices": [{"finish_reason": "length",
                                          "message": {"content": "", "reasoning_content": "thinking..."}}]})
            return Resp({"choices": [{"finish_reason": "stop",
                                      "message": {"content": '{"notes":[]}'}}]})

        with mock.patch.object(hub_config, "DB_PATH", BASE / "unused.db"), \
             mock.patch("memory_hub.llm.hub_llm.urllib.request.urlopen", side_effect=fake_urlopen):
            llm = {"backend": "api", "base": "https://offline.test/v1", "key": "k",
                   "model": "m", "role": "test"}
            out = hub_llm.call_llm(llm, "SYS", "USR", max_tokens=2500)
        self.assertEqual(out, '{"notes":[]}')
        self.assertEqual(calls, [2500, 7500])


if __name__ == "__main__":
    unittest.main()
