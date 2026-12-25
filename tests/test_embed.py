"""Tests for the semantic vector channel (no network calls)."""
import sys
import unittest
from array import array
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE / "src"))

from memory_hub.core import embed_index  # noqa: E402


class CosineTest(unittest.TestCase):
    def test_identical(self):
        self.assertAlmostEqual(embed_index.cosine(array("f", [1, 2, 3]), array("f", [1, 2, 3])), 1.0, places=5)

    def test_orthogonal(self):
        self.assertAlmostEqual(embed_index.cosine(array("f", [1, 0]), array("f", [0, 1])), 0.0, places=6)

    def test_zero_and_mismatch(self):
        self.assertEqual(embed_index.cosine(array("f", [0, 0]), array("f", [1, 1])), 0.0)
        self.assertEqual(embed_index.cosine(array("f", [1]), array("f", [1, 2])), 0.0)


class FuseRrfTest(unittest.TestCase):
    def test_shared_hit_wins(self):
        fused = embed_index.fuse_rrf(["a", "b"], {"c": 0.9, "a": 0.8})
        self.assertEqual(fused[0], "a")
        self.assertEqual(fused[1], "c")
        self.assertEqual(fused[2], "b")

    def test_threshold_filters_weak_vectors(self):
        self.assertEqual(embed_index.fuse_rrf(["a"], {"z": 0.1}), ["a"])

    def test_limit(self):
        self.assertEqual(len(embed_index.fuse_rrf([f"x{i}" for i in range(20)], {}, limit=8)), 8)


class DigestTextTest(unittest.TestCase):
    def test_text_and_hash(self):
        row = {"title": "T", "summary": "S", "decisions": "D", "entities": "E", "tags": "G"}
        self.assertEqual(embed_index.digest_text(row), "T\nS\nD\nE\nG")
        self.assertEqual(embed_index.text_hash("abc"), embed_index.text_hash("abc"))
        self.assertNotEqual(embed_index.text_hash("abc"), embed_index.text_hash("abd"))


if __name__ == "__main__":
    unittest.main()
