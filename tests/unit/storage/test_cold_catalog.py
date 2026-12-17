from __future__ import annotations

import os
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

from astreum.expression import bytes_
from astreum.storage.cold import (
    get_expr_from_cold_storage,
    get_exprs_from_cold_storage,
    put_expr_in_cold_storage,
)
from astreum.storage.cold import insert as insert_module
from astreum.storage.cold.catalog import ColdCatalog, get_catalog
from astreum.storage.cold.collate import collate_exprs
from astreum.storage.cold.merge import merge_exprs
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


def _make_node(cold_path: str) -> SimpleNamespace:
    config = config_setup(
        {
            "default_seed": None,
            "cold_storage_path": cold_path,
            "cold_storage_scale": "KB",
        }
    )
    node = SimpleNamespace(logger=_silent_logger(), config=config)
    setup_storage(node, config)
    return node


def _value_expr(value: int):
    return bytes_(value.to_bytes(64, "big", signed=False))


class TestColdCatalog(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.cold_path = self.temp_dir.name
        self.node = _make_node(self.cold_path)
        self.exprs = Path(self.cold_path) / "exprs"
        self.level_0 = self.exprs / "level_0"
        self.level_1 = self.exprs / "level_1"
        self.level_2 = self.exprs / "level_2"
        self.stored: dict[bytes, bytes] = {}
        self.next_value = 1

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _put(self, value: int | None = None) -> bytes:
        if value is None:
            value = self.next_value
            self.next_value += 1
        expr = _value_expr(value)
        expr_id = expr.hash()
        self.assertTrue(put_expr_in_cold_storage(self.node, expr))
        self.stored[expr_id] = expr.value
        return expr_id

    def _drive_to_level_1(self) -> None:
        limit = 400
        while not (self.level_1.exists() and any(self.level_1.glob("*_index"))):
            self._put()
            self.assertLess(self.next_value, limit, "did not collate to level_1")

    def _drive_to_level_2(self) -> None:
        limit = 800
        while not (self.level_2.exists() and any(self.level_2.glob("*_index"))):
            self._put()
            self.assertLess(self.next_value, limit, "did not merge to level_2")

    def _assert_get(self, expr_id: bytes) -> None:
        expr = get_expr_from_cold_storage(self.node, expr_id)
        self.assertIsNotNone(expr, f"missing expr {expr_id.hex()}")
        self.assertEqual(expr.value, self.stored[expr_id])

    def _assert_all_get(self, sample: int | None = None) -> None:
        ids = list(self.stored)
        if sample is not None and len(ids) > sample:
            ids = ids[:sample]
        for expr_id in ids:
            self._assert_get(expr_id)

    def _assert_totals_match_catalog(self) -> None:
        catalog = get_catalog(self.node, "exprs")
        self.assertIsNotNone(catalog)
        levels = {0}
        if self.exprs.exists():
            for entry in self.exprs.iterdir():
                name = entry.name
                if entry.is_dir() and name.startswith("level_") and name[6:].isdigit():
                    levels.add(int(name[6:]))
        for level in sorted(levels):
            level_path = self.exprs / f"level_{level}"
            expected = (
                insert_module._level_size(level_path) if level_path.exists() else 0
            )
            self.assertEqual(
                catalog.level_total(level),
                expected,
                f"level_{level} cached size mismatch",
            )

    def test_get_does_not_glob_after_warmup(self) -> None:
        self._drive_to_level_1()
        level_1_id = next(iter(self.stored))
        level_0_id = self._put()
        self._assert_get(level_1_id)
        self._assert_get(level_0_id)

        catalog = get_catalog(self.node, "exprs")
        self.assertGreater(catalog.open_handle_count(), 0)

        with (
            mock.patch.object(
                Path, "glob", side_effect=AssertionError("Path.glob called")
            ),
            mock.patch.object(
                Path, "exists", side_effect=AssertionError("Path.exists called")
            ),
            mock.patch.object(
                Path, "is_dir", side_effect=AssertionError("Path.is_dir called")
            ),
        ):
            self._assert_get(level_0_id)
            self._assert_get(level_1_id)
            batch = get_exprs_from_cold_storage(
                self.node, [level_0_id, level_1_id]
            )
        self.assertEqual(set(batch), {level_0_id, level_1_id})
        self.assertEqual(batch[level_0_id].value, self.stored[level_0_id])
        self.assertEqual(batch[level_1_id].value, self.stored[level_1_id])

    def test_catalog_refreshes_on_collate_and_merge(self) -> None:
        # Drive automatic put -> collate -> merge to level_2.
        self._drive_to_level_2()
        self.assertTrue(any(self.level_2.glob("*_index")))
        self._assert_all_get()

        # A fresh put stays in level_0; gets hit at level_0 and level_2.
        fresh_id = self._put()
        self.assertTrue((self.level_0 / f"{fresh_id.hex().upper()}.bin").exists())
        self._assert_get(fresh_id)
        self._assert_all_get()

        # Direct collate call (no node hook) publishes a new level_1 segment.
        self.assertTrue(collate_exprs(self.exprs, self.node.logger))
        self.assertFalse(
            any(self.level_0.glob("*.bin")), "level_0 should be empty after collate"
        )
        self.assertTrue(any(self.level_1.glob("*_index")))
        self._assert_get(fresh_id)
        self._assert_all_get()

        # Direct merge call moves level_1 into level_2.
        self.assertTrue(merge_exprs(self.exprs, 1))
        self.assertFalse(
            any(self.level_1.glob("*_index")),
            "level_1 indexes should be cleared after merge",
        )
        self._assert_get(fresh_id)
        self._assert_all_get()

        # Cached entry counts are populated and handles are reused.
        catalog = get_catalog(self.node, "exprs")
        state = catalog.get_level(2)
        self.assertTrue(state.segments)
        for segment in state.segments:
            handle, count = catalog.index_handle(segment)
            self.assertIsNotNone(segment.entry_count)
            self.assertGreater(count, 0)
            self.assertIs(catalog.index_handle(segment)[0], handle)

    def test_level_size_cache_matches_disk(self) -> None:
        self._assert_totals_match_catalog()

        for _ in range(3):
            self._put()
        self._assert_totals_match_catalog()

        self._drive_to_level_1()
        self._assert_totals_match_catalog()

        self.assertTrue(merge_exprs(self.exprs, 1))
        self._assert_totals_match_catalog()

        self._put()
        self.assertTrue(collate_exprs(self.exprs, self.node.logger))
        self._assert_totals_match_catalog()

    def test_insert_uses_catalog_level_totals(self) -> None:
        with mock.patch.object(
            insert_module,
            "_level_size",
            side_effect=AssertionError("_level_size should not be called"),
        ):
            self._drive_to_level_1()
        self.assertTrue(any(self.level_1.glob("*_index")))

    def test_handles_closed_before_unlink(self) -> None:
        self._drive_to_level_1()
        earlier_id = next(iter(self.stored))
        self._assert_get(earlier_id)

        catalog = get_catalog(self.node, "exprs")
        self.assertGreater(catalog.open_handle_count(), 0)

        fresh_id = self._put()
        real_unlink = Path.unlink
        unlinked: list[Path] = []

        def guarded_unlink(path_self, *args, **kwargs):
            self.assertEqual(
                catalog.open_handle_count(),
                0,
                f"cached index handle open before unlink of {path_self}",
            )
            unlinked.append(path_self)
            return real_unlink(path_self, *args, **kwargs)

        # Collate closes cached handles before it unlinks level_0 source files.
        with mock.patch.object(Path, "unlink", guarded_unlink):
            self.assertTrue(collate_exprs(self.exprs, self.node.logger))
        self.assertTrue(unlinked, "collate did not unlink any level_0 files")

        # Warm a cached level_1 index handle again, then merge level_1.
        self._assert_get(earlier_id)
        self._assert_get(fresh_id)
        self.assertGreater(catalog.open_handle_count(), 0)
        unlinked.clear()
        with mock.patch.object(Path, "unlink", guarded_unlink):
            self.assertTrue(merge_exprs(self.exprs, 1))
        self.assertTrue(unlinked, "merge did not unlink any level_1 files")
        self.assertFalse(any(self.level_1.glob("*_index")))
        self.assertEqual(catalog.open_handle_count(), 0)

        # Both old and newly collated values are still readable from level_2.
        self._assert_get(earlier_id)
        self._assert_get(fresh_id)

    def test_get_falls_back_when_catalog_refresh_fails(self) -> None:
        self._drive_to_level_1()
        expr_id = next(iter(self.stored))
        catalog = get_catalog(self.node, "exprs")
        catalog.invalidate()

        with mock.patch.object(
            ColdCatalog,
            "_rebuild_level",
            side_effect=OSError("catalog refresh failed"),
        ):
            self._assert_get(expr_id)
            batch = get_exprs_from_cold_storage(self.node, [expr_id])
        self.assertEqual(batch[expr_id].value, self.stored[expr_id])

    def test_startup_catalog_initialization_matches_disk(self) -> None:
        self._drive_to_level_2()
        record_id = b"\xbb" * 32
        self.assertTrue(
            put_record_in_cold_storage(self.node, record_id, [b"\x01" * 32])
        )
        records_dir = Path(self.cold_path) / "records"
        self.assertTrue(collate_exprs(records_dir, self.node.logger))

        restarted = _make_node(self.cold_path)
        for table, expected_present in (("exprs", 2), ("records", 1)):
            table_dir = Path(self.cold_path) / table
            catalog = get_catalog(restarted, table)
            self.assertIsNotNone(catalog)
            self.assertTrue(catalog.has_level_0())
            expected_levels: dict[int, int] = {}
            for entry in table_dir.iterdir():
                name = entry.name
                if not (entry.is_dir() and name.startswith("level_") and name[6:].isdigit()):
                    continue
                level = int(name[6:])
                expected_levels[level] = insert_module._level_size(entry)
                self.assertIn(level, catalog._levels, f"{table} level_{level} not primed")
                state = catalog._levels[level]
                self.assertTrue(state.exists)
                self.assertEqual(state.total_bytes, expected_levels[level])
                self.assertEqual(state.mtime_ns, os.stat(entry).st_mtime_ns)
            self.assertIn(expected_present, expected_levels)
            with mock.patch("os.scandir", side_effect=OSError("no rescan")):
                for level, expected in expected_levels.items():
                    self.assertEqual(catalog.level_total(level), expected)


if __name__ == "__main__":
    unittest.main()
