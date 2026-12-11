import sys
import unittest
from pathlib import Path
from queue import Queue
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[3]
SRC_DIR = ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from astreum.communication.processors.incoming import _mempool_full


def _node(limit, queued):
    queue = Queue()
    for index in range(queued):
        queue.put(index)
    return SimpleNamespace(
        config=SimpleNamespace(max_mempool_txs=limit),
        _validation_transaction_queue=queue,
    )


class TestMempoolLimit(unittest.TestCase):
    def test_zero_holds_no_limit(self):
        self.assertFalse(_mempool_full(_node(0, 100)))

    def test_below_the_limit_has_room(self):
        self.assertFalse(_mempool_full(_node(4, 3)))

    def test_at_the_limit_is_full(self):
        self.assertTrue(_mempool_full(_node(4, 4)))


if __name__ == "__main__":
    unittest.main()
