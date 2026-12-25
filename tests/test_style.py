"""Style guardrails for the converged codebase."""
import sys
import unittest
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE / "src"))


class StyleTest(unittest.TestCase):
    def test_source_line_length(self):
        src = BASE / "src" / "memory_hub"
        long = [f"{f.relative_to(src)}:{i}" for f in src.rglob("*.py")
                for i, line in enumerate(f.read_text("utf-8").splitlines(), 1)
                if len(line) > 160]
        self.assertEqual(long, [], f"lines over 160 chars: {long[:10]}")

    def test_tool_catalog_shape(self):
        from memory_hub.server.mcp_server import TOOLS

        names = [t["name"] for t in TOOLS]
        self.assertEqual(len(names), 17)
        self.assertEqual(len(set(names)), 17)
        for t in TOOLS:
            self.assertTrue(t["description"])
            self.assertEqual(t["inputSchema"]["type"], "object")


if __name__ == "__main__":
    unittest.main()
