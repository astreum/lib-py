"""A built block is kept while peers can still adopt it."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[4]
for path in (ROOT, ROOT / "src"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from astreum.consensus.validation.worker import _block_is_unadoptable  # noqa: E402


class TestBlockIsUnadoptable(unittest.TestCase):
    @staticmethod
    def _block(timestamp):
        return SimpleNamespace(timestamp=timestamp)

    def test_a_block_inside_the_window_is_kept(self):
        self.assertFalse(_block_is_unadoptable(self._block(100), 109.0, 10))

    def test_a_block_at_the_edge_of_the_window_is_kept(self):
        self.assertFalse(_block_is_unadoptable(self._block(100), 110.0, 10))

    def test_a_block_past_the_window_is_dropped(self):
        self.assertTrue(_block_is_unadoptable(self._block(100), 111.0, 10))

    def test_a_negative_window_never_drops(self):
        self.assertFalse(_block_is_unadoptable(self._block(100), 10_000.0, -1))


if __name__ == "__main__":
    unittest.main()
