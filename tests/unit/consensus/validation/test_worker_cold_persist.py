"""A block is dropped when any of its cells fails to persist."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[4]
for path in (ROOT, ROOT / "src"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from astreum.consensus.validation import worker as worker_module  # noqa: E402
from astreum.consensus.validation.worker import _store_block_cells  # noqa: E402
from astreum.expression import int_  # noqa: E402


class TestStoreBlockCells(unittest.TestCase):
    def test_counts_every_failed_write(self):
        block = int_(1)
        pending = [int_(2), int_(3)]
        with mock.patch.object(
            worker_module,
            "put_expr_in_cold_storage",
            side_effect=[True, False, True],
        ) as store:
            failed = _store_block_cells(mock.Mock(), block, pending)
        self.assertEqual(failed, 1)
        self.assertEqual(store.call_count, 3)

    def test_reports_zero_when_every_write_succeeds(self):
        with mock.patch.object(
            worker_module,
            "put_expr_in_cold_storage",
            return_value=True,
        ):
            self.assertEqual(
                _store_block_cells(mock.Mock(), int_(1), [int_(2)]), 0
            )

    def test_skips_when_cold_storage_is_disabled(self):
        node = mock.Mock()
        node.config.cold_storage_path = None
        with mock.patch.object(
            worker_module, "put_expr_in_cold_storage"
        ) as store:
            self.assertEqual(
                _store_block_cells(node, int_(1), [int_(2)]), 0
            )
        store.assert_not_called()
