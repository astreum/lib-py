from __future__ import annotations

import os
import random
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
SRC_DIR = ROOT / "src"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from astreum.expression import Expr, bytes_, int_, symbol, link, get_expr_tag, get_expr_builtin_tag
from astreum.node import Node
from astreum.storage.cold import get_expr_from_cold_storage
from astreum.storage.cold import put_expr_in_cold_storage
from astreum.storage.cold import insert as insert_module
from astreum.storage.cold.collate import collate_exprs


class TestColdStorage(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.node = Node(
            {
                "cold_storage_path": self.temp_dir.name,
                "cold_storage_scale": "KB",
                "default_seed": None,
                "verbose": False,
            }
        )

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    @staticmethod
    def _make_expr(value: int) -> Expr:
        data = value.to_bytes(64, "big", signed=False)
        return bytes_(data)

    def test_compaction_merges_to_level_2(self) -> None:
        level_2_path = Path(self.temp_dir.name) / "exprs" / "level_2"
        expected: dict[bytes, bytes] = {}

        max_atoms = 64
        for value in range(1, max_atoms + 1):
            expr = self._make_expr(value)
            expr_id = expr.hash()
            expected[expr_id] = expr.value
            stored = put_expr_in_cold_storage(self.node, expr)
            self.assertTrue(stored, "failed to store expr")
            if level_2_path.exists() and any(level_2_path.glob("*_index")):
                break
        else:
            self.fail("cold storage did not merge into level_2")

        self.assertTrue(level_2_path.exists(), "level_2 directory missing")
        self.assertTrue(any(level_2_path.glob("*_data")), "level_2 data file missing")
        level_1_path = Path(self.temp_dir.name) / "exprs" / "level_1"
        if level_1_path.exists():
            self.assertFalse(
                any(level_1_path.glob("*_index")),
                "level_1 index files should be cleared after merge",
            )
            self.assertFalse(
                any(level_1_path.glob("*_data")),
                "level_1 data files should be cleared after merge",
            )

        rng = random.Random(1337)
        sample_size = min(5, len(expected))
        for expr_id in rng.sample(list(expected.keys()), k=sample_size):
            expr = get_expr_from_cold_storage(self.node, expr_id)
            self.assertIsNotNone(expr, "missing expr after compaction")
            self.assertEqual(get_expr_builtin_tag(expr), "bytes", "expected Bytes expr")
            self.assertEqual(expr.value, expected[expr_id], "expr data mismatch")

    def _store_and_retrieve(self, expr: Expr) -> Expr:
        expr_id = expr.hash()
        stored = put_expr_in_cold_storage(self.node, expr)
        self.assertTrue(stored, f"failed to store {get_expr_builtin_tag(expr)} expr")
        retrieved = get_expr_from_cold_storage(self.node, expr_id)
        self.assertIsNotNone(retrieved, f"missing {get_expr_builtin_tag(expr)} expr after store")
        self.assertEqual(retrieved.hash(), expr_id)
        return retrieved

    def test_store_int(self) -> None:
        e = int_(42)
        r = self._store_and_retrieve(e)
        self.assertEqual(get_expr_tag(r, self.node), "int")
        self.assertEqual(r.hash(), e.hash())

    def test_store_int_zero(self) -> None:
        e = int_(0)
        r = self._store_and_retrieve(e)
        self.assertEqual(get_expr_tag(r, self.node), "int")
        self.assertEqual(r.hash(), e.hash())

    def test_store_int_negative(self) -> None:
        e = int_(-1)
        r = self._store_and_retrieve(e)
        self.assertEqual(get_expr_tag(r, self.node), "int")
        self.assertEqual(r.hash(), e.hash())

    def test_store_bytes(self) -> None:
        e = bytes_(b"hello")
        r = self._store_and_retrieve(e)
        self.assertEqual(get_expr_builtin_tag(r), "bytes")
        self.assertEqual(r.value, b"hello")

    def test_store_symbol(self) -> None:
        e = symbol("foo")
        r = self._store_and_retrieve(e)
        self.assertEqual(get_expr_builtin_tag(r), "symbol")
        self.assertEqual(r.value, "foo")

    def test_store_link(self) -> None:
        e = link(int_(1), int_(2))
        r = self._store_and_retrieve(e)
        self.assertEqual(get_expr_builtin_tag(r), "link")
        self.assertIsNotNone(r.head_hash)
        self.assertIsNotNone(r.tail_hash)
        self.assertEqual(r.head_hash, int_(1).hash())
        self.assertEqual(r.tail_hash, int_(2).hash())

    def test_store_link_with_hash_references(self) -> None:
        head_hash = b"\x11" * 32
        tail_hash = b"\x22" * 32
        e = Expr("link", head_hash=head_hash, tail_hash=tail_hash)
        r = self._store_and_retrieve(e)
        self.assertEqual(get_expr_builtin_tag(r), "link")
        self.assertEqual(r.head_hash, head_hash)
        self.assertEqual(r.tail_hash, tail_hash)


class TestColdStorageEmptyCell(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.node = Node(
            {
                "cold_storage_path": self.temp_dir.name,
                "cold_storage_scale": "KB",
                "default_seed": None,
                "verbose": False,
            }
        )

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_refuses_an_empty_encoding(self) -> None:
        expr = int_(1)
        level_0 = Path(self.temp_dir.name) / "exprs" / "level_0"
        with (
            mock.patch(
                "astreum.storage.cold.insert.encode_expr_to_bytes",
                return_value=b"",
            ),
            mock.patch.object(self.node.logger, "error") as log_error,
        ):
            stored = put_expr_in_cold_storage(self.node, expr)
        self.assertFalse(stored)
        self.assertFalse(
            (level_0 / f"{expr.hash().hex().upper()}.bin").exists(),
            "a refused cell must not create a file",
        )
        self.assertEqual(self.node.cold_storage_size, 0)
        log_error.assert_called_once()

    def test_a_valid_cell_is_renamed_into_place(self) -> None:
        expr = int_(1)
        level_0 = Path(self.temp_dir.name) / "exprs" / "level_0"
        real_replace = os.replace
        seen: list[tuple[str, str]] = []

        def record_replace(src, dst):
            seen.append((str(src), str(dst)))
            real_replace(src, dst)

        with mock.patch(
            "astreum.storage.cold.insert.os.replace",
            side_effect=record_replace,
        ):
            self.assertTrue(put_expr_in_cold_storage(self.node, expr))

        cell = level_0 / f"{expr.hash().hex().upper()}.bin"
        self.assertTrue(cell.exists())
        self.assertTrue(cell.read_bytes())
        self.assertEqual(
            seen[-1][1],
            str(cell),
            "the parent cell must be renamed to its final name last",
        )
        self.assertFalse(list(level_0.glob("*.tmp")))

    def test_refuses_a_parent_when_a_child_is_refused(self) -> None:
        child = int_(1)
        parent = link(child, int_(2))
        level_0 = Path(self.temp_dir.name) / "exprs" / "level_0"
        real_encode = insert_module.encode_expr_to_bytes

        with (
            mock.patch(
                "astreum.storage.cold.insert.encode_expr_to_bytes",
                side_effect=lambda e: b"" if e is child else real_encode(e),
            ),
            mock.patch.object(self.node.logger, "error") as log_error,
        ):
            stored = put_expr_in_cold_storage(self.node, parent)

        self.assertFalse(stored)
        self.assertFalse(
            (level_0 / f"{parent.hash().hex().upper()}.bin").exists(),
            "a parent must not be stored when a child was refused",
        )
        log_error.assert_called_once()

    def test_collation_quarantines_a_zero_byte_cell(self) -> None:
        store_dir = Path(self.temp_dir.name) / "exprs"
        level_0 = store_dir / "level_0"
        level_0.mkdir(parents=True, exist_ok=True)
        dead = level_0 / f"{'AB' * 32}.bin"
        dead.write_bytes(b"")
        live = level_0 / f"{'CD' * 32}.bin"
        live.write_bytes(b"\x00" + b"\x11" * 64)

        with mock.patch.object(self.node.logger, "error") as log_error:
            self.assertTrue(collate_exprs(store_dir, self.node.logger))

        self.assertFalse(dead.exists())
        self.assertTrue((level_0 / "quarantine" / dead.name).exists())
        self.assertFalse(live.exists())
        index = next((store_dir / "level_1").glob("*_index"))
        self.assertEqual(int.from_bytes(index.read_bytes()[:64], "big"), 1)
        log_error.assert_called_once()

    def test_a_quarantined_cell_does_not_stop_the_next_collation(self) -> None:
        store_dir = Path(self.temp_dir.name) / "exprs"
        level_0 = store_dir / "level_0"
        level_0.mkdir(parents=True, exist_ok=True)
        (level_0 / f"{'AB' * 32}.bin").write_bytes(b"")
        collate_exprs(store_dir, self.node.logger)
        self.assertFalse(
            list(level_0.glob("*.bin")),
            "the empty file must leave level_0",
        )
        (level_0 / f"{'EF' * 32}.bin").write_bytes(b"\x00" + b"\x22" * 64)
        self.assertTrue(
            collate_exprs(store_dir, self.node.logger),
            "one empty file must not wedge collation forever",
        )


if __name__ == "__main__":
    unittest.main()
