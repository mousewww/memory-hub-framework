"""Tests for backup pruning (dry-run, retention, milestone manifest)."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE / "src"))

from memory_hub.pipeline import backup_prune  # noqa: E402


def touch(p: Path, size: int = 1024):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"x" * size)


class BackupPruneTest(unittest.TestCase):
    def test_dry_run_then_apply(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            for d in ("2026-12-24", "2026-12-23", "2026-12-22", "2026-12-15", "2026-12-01"):
                touch(base / "daily" / f"{d}.db", 2048)
            for name in ("pre-a.db", "pre-b.db", "pre-c.db", "pre-d.db", "release_old"):
                touch(base / name / "hot-memory.db" if name == "release_old" else base / name, 1024)

            p = backup_prune.plan(keep_daily=2, keep_weekly=1, keep_milestones=2, backups_dir=base)
            self.assertEqual(sorted(p["keep_daily"]),
                             ["2026-12-15.db", "2026-12-23.db", "2026-12-24.db"])
            self.assertEqual(len(p["keep_milestones"]), 2)
            self.assertEqual(len(p["delete"]), 5)

            # dry-run leaves files untouched
            res = backup_prune.plan(keep_daily=2, keep_weekly=1,
                                    keep_milestones=2, backups_dir=base)
            self.assertEqual(len(res["delete"]), 5)
            self.assertEqual(len(list((base / "daily").glob("*.db"))), 5)

            done = backup_prune.apply(res, backups_dir=base)
            self.assertEqual(done["deleted"], 5)
            self.assertEqual(len(list((base / "daily").glob("*.db"))), 3)
            manifests = list(base.glob("prune-manifest-*.json"))
            self.assertEqual(len(manifests), 1)
            data = json.loads(manifests[0].read_text("utf-8"))
            self.assertEqual(data["freed_bytes"], sum(x["bytes"] for x in res["delete"]))


if __name__ == "__main__":
    unittest.main()
