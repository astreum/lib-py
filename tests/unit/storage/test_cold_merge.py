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

from astreum.expression import bytes_
from astreum.expression.encoding import encode_expr_to_bytes
from astreum.storage.cold import (
    get_expr_from_cold_storage,
    get_exprs_from_cold_storage,
)
from astreum.storage.cold.merge import merge_exprs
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


def _write_segment(
    store_dir: Path,
    level: int,
    file_number: int,
    entries: list[tuple[bytes, bytes]],
) -> tuple[Path, Path]:
    level_path = store_dir / f"level_{level}"
    level_path.mkdir(parents=True, exist_ok=True)
    ordered = sorted(entries, key=lambda item: item[0])
    index_path = level_path / f"{file_number}_index"
    data_path = level_path / f"{file_number}_data"
    position = 0
    with index_path.open("wb") as index_file, data_path.open("wb") as data_file:
        index_file.write(len(ordered).to_bytes(64, "big", signed=False))
        for key, payload in ordered:
            if len(key) != 32:
                raise ValueError("keys must be 32 bytes")
            index_file.write(key)
            index_file.write(position.to_bytes(64, "big", signed=False))
            index_file.write(len(payload).to_bytes(64, "big", signed=False))
            data_file.write(payload)
            position += len(payload)
    return index_path, data_path


class TestColdMerge(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.cold_path = self.temp_dir.name
        self.node = _make_node(self.cold_path)
        self.store_dir = Path(self.cold_path) / "exprs"
        self.level_1 = self.store_dir / "level_1"
        self.level_2 = self.store_dir / "level_2"

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_merge_duplicate_uses_highest_segment(self) -> None:
        key = b"\x11" * 32
        low = encode_expr_to_bytes(bytes_(b"low"))
        high = encode_expr_to_bytes(bytes_(b"high"))
        _write_segment(self.store_dir, 1, 2, [(key, low)])
        _write_segment(self.store_dir, 1, 10, [(key, high)])

        before_single = get_expr_from_cold_storage(self.node, key)
        self.assertIsNotNone(before_single)
        self.assertEqual(before_single.value, b"high")
        before_batch = get_exprs_from_cold_storage(self.node, [key])
        self.assertEqual(set(before_batch), {key})
        self.assertEqual(before_batch[key].value, b"high")

        real_glob = Path.glob

        def lexicographic_glob(path_self, pattern):
            results = list(real_glob(path_self, pattern))
            if path_self == self.level_1 and pattern == "*_index":
                # "10_index" sorts before "2_index" lexicographically,
                # so an unsorted merge would let segment 2 win.
                return iter(sorted(results, key=lambda path: path.name))
            return iter(results)

        with mock.patch.object(Path, "glob", lexicographic_glob):
            self.assertTrue(merge_exprs(self.store_dir, 1))

        self.assertFalse(list(self.level_1.glob("*_index")))
        self.assertFalse(list(self.level_1.glob("*_data")))
        index_files = list(self.level_2.glob("*_index"))
        self.assertEqual(len(index_files), 1)
        data_path = index_files[0].with_name(
            index_files[0].name.replace("_index", "_data")
        )
        self.assertEqual(data_path.read_bytes(), high)

        after_single = get_expr_from_cold_storage(self.node, key)
        self.assertIsNotNone(after_single)
        self.assertEqual(after_single.value, b"high")
        after_batch = get_exprs_from_cold_storage(self.node, [key])
        self.assertEqual(set(after_batch), {key})
        self.assertEqual(after_batch[key].value, b"high")

    def test_merge_unlinks_index_before_data(self) -> None:
        key_a = b"\x21" * 32
        key_b = b"\x22" * 32
        payload_a = encode_expr_to_bytes(bytes_(b"a"))
        payload_b = encode_expr_to_bytes(bytes_(b"b"))
        _write_segment(self.store_dir, 1, 2, [(key_a, payload_a)])
        _write_segment(self.store_dir, 1, 10, [(key_b, payload_b)])

        real_unlink = Path.unlink
        order: list[Path] = []

        def recording_unlink(path_self, *args, **kwargs):
            order.append(path_self)
            return real_unlink(path_self, *args, **kwargs)

        with mock.patch.object(Path, "unlink", recording_unlink):
            self.assertTrue(merge_exprs(self.store_dir, 1))

        self.assertTrue(any(self.level_2.glob("*_index")))
        for number in (2, 10):
            index_path = self.level_1 / f"{number}_index"
            data_path = self.level_1 / f"{number}_data"
            self.assertIn(index_path, order)
            self.assertIn(data_path, order)
            self.assertLess(
                order.index(index_path),
                order.index(data_path),
                f"segment {number} index must be unlinked before its data",
            )

    def test_merge_survives_unlink_failure(self) -> None:
        key = b"\x31" * 32
        payload = encode_expr_to_bytes(bytes_(b"survives"))
        _write_segment(self.store_dir, 1, 2, [(key, payload)])

        real_unlink = Path.unlink
        unlink_calls = {"count": 0}

        def flaky_unlink(path_self, *args, **kwargs):
            unlink_calls["count"] += 1
            if unlink_calls["count"] == 1:
                raise OSError("simulated unlink failure")
            return real_unlink(path_self, *args, **kwargs)

        warnings: list[tuple] = []
        logger = SimpleNamespace(
            info=lambda *a, **k: None,
            error=lambda *a, **k: None,
            warning=lambda *a, **k: warnings.append(a),
            debug=lambda *a, **k: None,
            exception=lambda *a, **k: None,
        )
        with mock.patch.object(Path, "unlink", flaky_unlink):
            self.assertTrue(merge_exprs(self.store_dir, 1, logger))

        self.assertTrue(warnings, "unlink failure should be logged")
        self.assertTrue(any(self.level_2.glob("*_index")))
        # The failed index unlink keeps the source pair intact so the level
        # never holds index-without-data.
        self.assertTrue((self.level_1 / "2_index").exists())
        self.assertTrue((self.level_1 / "2_data").exists())
        stored = get_expr_from_cold_storage(self.node, key)
        self.assertIsNotNone(stored)
        self.assertEqual(stored.value, b"survives")

        # The next compaction sweeps the leftovers.
        self.assertTrue(merge_exprs(self.store_dir, 1, logger))
        self.assertFalse(list(self.level_1.glob("*_index")))
        self.assertFalse(list(self.level_1.glob("*_data")))
        stored = get_expr_from_cold_storage(self.node, key)
        self.assertIsNotNone(stored)
        self.assertEqual(stored.value, b"survives")


if __name__ == "__main__":
    unittest.main()
