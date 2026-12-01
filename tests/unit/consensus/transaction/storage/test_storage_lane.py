"""An absent lane winner is nil, not a 32-byte zero value.

A lane is ``(block_hash height winner)``. The winner is an expression: NIL
when no provider has won the lane, the winner value otherwise. The chain
stores the absence as NIL, so the encoder writes NIL and the parser accepts
it.
"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[5]
SRC_DIR = ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from astreum.consensus.transaction.storage.model import (  # noqa: E402
    StorageLane,
    storage_lane_from_expr,
    storage_lane_to_expr,
)
from astreum.expression import (  # noqa: E402
    Expr,
    NIL,
    ZERO32,
    int_,
    link,
    resolve_list_exprs,
)


class _Node:
    pass


def _lane_expr(winner):
    block = Expr("link", head_hash=b"\x22" * 32)
    return link(block, link(int_(5), link(winner, NIL)))


class TestLaneWinner(unittest.TestCase):
    def setUp(self):
        self.node = _Node()

    def test_unclaimed_lane_parses_with_no_winner(self):
        lane = storage_lane_from_expr(self.node, _lane_expr(NIL))
        self.assertIsNotNone(lane)
        self.assertEqual(lane.winner, ZERO32)

    def test_unclaimed_lane_encodes_nil(self):
        lane = storage_lane_to_expr(StorageLane(b"\x22" * 32, 5, ZERO32))
        items, missed = resolve_list_exprs(self.node, lane)
        self.assertEqual(missed, [])
        self.assertEqual(len(items), 3)
        self.assertIs(items[2], NIL)


if __name__ == "__main__":
    unittest.main()
