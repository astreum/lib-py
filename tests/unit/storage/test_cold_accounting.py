from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
SRC_DIR = ROOT / "src"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from astreum.expression import bytes_, link
from astreum.expression.encoding import encode_expr_to_bytes
from astreum.storage.cold import (
    get_expr_from_cold_storage,
    put_expr_in_cold_storage,
)
from astreum.storage.cold import insert as insert_module
from astreum.storage.records import put_record_in_cold_storage
from astreum.storage.setup import setup_storage
from astreum.utils.config import config_setup


def _silent_logger():
    return SimpleNamespace(
        info=lambda *a, **k: None,
        error=lambda *a, **k: None,
        warning=lambda *a, **k: None,
        debug=lambda *a, **k: None,
        exception=lambda *a, **k: None,
    )


def _make_node(
    cold_path: str,
    *,
    scale: str = "KB",
    max_level_0_files: int | None = None,
) -> SimpleNamespace:
    raw = {
        "default_seed": None,
        "cold_storage_path": cold_path,
        "cold_storage_scale": scale,
    }
    if max_level_0_files is not None:
        raw["cold_storage_max_level_0_files"] = max_level_0_files
    config = config_setup(raw)
    node = SimpleNamespace(logger=_silent_logger(), config=config)
    setup_storage(node, config)
    return node


class TestColdAccounting(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.cold_path = self.temp_dir.name
        self.root = Path(self.cold_path)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_overwrite_does_not_inflate_counters(self) -> None:
        node = _make_node(self.cold_path)
        expr = bytes_(b"hello")
        encoded_len = len(encode_expr_to_bytes(expr))

        for _ in range(3):
            self.assertTrue(put_expr_in_cold_storage(node, expr))

        self.assertEqual(node.cold_storage_level_0_size, encoded_len)
        self.assertEqual(node.cold_storage_size, encoded_len)
        self.assertEqual(node.cold_storage_level_0_files, 1)
        self.assertEqual(
            len(list((self.root / "exprs" / "level_0").glob("*.bin"))), 1
        )

    def test_recursive_link_puts_do_not_inflate_per_unique_cell(self) -> None:
        node = _make_node(self.cold_path, scale="GB")
        leaf = bytes_(b"same-leaf")
        inner = link(leaf, leaf)
        outer = link(inner, inner)
        unique_cells = {leaf.hash(): leaf, inner.hash(): inner, outer.hash(): outer}

        self.assertTrue(put_expr_in_cold_storage(node, outer))

        expected_bytes = sum(
            len(encode_expr_to_bytes(cell)) for cell in unique_cells.values()
        )
        self.assertEqual(node.cold_storage_level_0_files, len(unique_cells))
        self.assertEqual(node.cold_storage_level_0_size, expected_bytes)
        self.assertEqual(node.cold_storage_size, expected_bytes)

        level_0 = self.root / "exprs" / "level_0"
        files = {
            path.name: path.stat().st_size for path in level_0.glob("*.bin")
        }
        expected_files = {
            f"{expr_id.hex().upper()}.bin": len(encode_expr_to_bytes(cell))
            for expr_id, cell in unique_cells.items()
        }
        self.assertEqual(files, expected_files)

    def test_file_count_cap_triggers_collate(self) -> None:
        max_files = 4
        node = _make_node(
            self.cold_path, scale="GB", max_level_0_files=max_files
        )
        level_0 = self.root / "exprs" / "level_0"
        level_1 = self.root / "exprs" / "level_1"

        for value in range(max_files):
            self.assertTrue(
                put_expr_in_cold_storage(
                    node, bytes_(value.to_bytes(32, "big", signed=False))
                )
            )
            self.assertEqual(node.cold_storage_level_0_files, value + 1)
        self.assertFalse(any(level_1.glob("*_index")))
        self.assertEqual(node.cold_storage_level_0_files, max_files)

        self.assertTrue(
            put_expr_in_cold_storage(
                node, bytes_(max_files.to_bytes(32, "big", signed=False))
            )
        )

        self.assertTrue(any(level_1.glob("*_index")))
        self.assertFalse(list(level_0.glob("*.bin")))
        self.assertEqual(node.cold_storage_level_0_files, 0)
        self.assertEqual(node.cold_storage_level_0_size, 0)
        for value in range(max_files + 1):
            expr = bytes_(value.to_bytes(32, "big", signed=False))
            stored = get_expr_from_cold_storage(node, expr.hash())
            self.assertIsNotNone(stored)
            self.assertEqual(stored.value, expr.value)

    def test_level_stat_error_does_not_fail_the_put(self) -> None:
        node = _make_node(
            self.cold_path, scale="KB", max_level_0_files=1
        )
        first = bytes_(b"first")
        self.assertTrue(put_expr_in_cold_storage(node, first))
        second = bytes_(b"second")
        with (
            mock.patch.object(insert_module, "get_catalog", return_value=None),
            mock.patch.object(insert_module, "_level_size", return_value=None),
            mock.patch.object(node.logger, "warning") as log_warning,
        ):
            self.assertTrue(put_expr_in_cold_storage(node, second))
        log_warning.assert_called()
        stored = get_expr_from_cold_storage(node, second.hash())
        self.assertIsNotNone(stored, "the written cell must remain readable")
        self.assertEqual(stored.value, second.value)

    def test_startup_recomputes_file_count(self) -> None:
        node = _make_node(self.cold_path)
        exprs = [bytes_(f"cell-{value}".encode()) for value in range(3)]
        for expr in exprs:
            self.assertTrue(put_expr_in_cold_storage(node, expr))
        self.assertTrue(
            put_record_in_cold_storage(node, b"\xaa" * 32, [b"\x01" * 32])
        )
        self.assertEqual(node.cold_storage_level_0_files, 3)
        self.assertEqual(node.records_level_0_files, 1)

        restarted = _make_node(self.cold_path)
        self.assertEqual(restarted.cold_storage_level_0_files, 3)
        self.assertEqual(restarted.records_level_0_files, 1)
        self.assertEqual(
            restarted.cold_storage_level_0_size,
            sum(len(encode_expr_to_bytes(expr)) for expr in exprs),
        )
        self.assertEqual(
            restarted.records_level_0_size,
            len(encode_expr_to_bytes(bytes_(b"\x01" * 32))),
        )


if __name__ == "__main__":
    unittest.main()
