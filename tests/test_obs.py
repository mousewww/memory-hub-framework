"""Tests for unified run-id observability."""
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE / "src"))

from memory_hub.managers import hub_obs  # noqa: E402


class ObsTest(unittest.TestCase):
    def test_emit_and_recent_by_run_id(self):
        with tempfile.TemporaryDirectory() as td:
            c = sqlite3.connect(str(Path(td) / "o.db"))
            try:
                with hub_obs.run_context() as rid:
                    hub_obs.emit(c, "mcp", "memory_recall", {"zero": False})
                    self.assertEqual(hub_obs.current_run_id()[0], rid)
                    hub_obs.emit(c, "critic", "verdict", {"verdict": "confirm"})
                rows = hub_obs.recent(c, run_id=rid)
                self.assertEqual(len(rows), 2)
                self.assertEqual({r["stage"] for r in rows}, {"mcp", "critic"})
                self.assertEqual(len(hub_obs.recent(c)), 2)
            finally:
                c.close()

    def test_schema_is_idempotent(self):
        with tempfile.TemporaryDirectory() as td:
            c = sqlite3.connect(str(Path(td) / "o.db"))
            try:
                hub_obs.ensure_schema(c, commit=True)
                hub_obs.ensure_schema(c, commit=True)
                self.assertEqual(hub_obs.recent(c), [])
            finally:
                c.close()


if __name__ == "__main__":
    unittest.main()
